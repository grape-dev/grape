"""runtime 域对外 lib（进程内 import，使用 runtime 自己的 DSN）。

约定（见 plan-lib-three-node §11.3，为将来切 Remote 预留）：
- 只返回 JSON 友好类型（dict/list/基础类型），不返回游标/行对象
- 列表函数支持批量或 limit/offset
- 写函数接受 idempotency_key（最终一致 + 补偿，非强事务）
"""
from __future__ import annotations
from src.kernel.config import log

import json
import threading
import time
from contextlib import contextmanager
from typing import Any

# 2026-11-19：`Request` 出现在 `require_credential(request: Request)` 的注解里。
# 本模块 `from __future__ import annotations` 使注解是字符串，但 FastAPI 在运行期
# 按**模块全局名**解析依赖签名：仅有 TYPE_CHECKING 导入会让注解停在
# ForwardRef('Request')，端点把 request 当必填 query 参数 → 全量 422，且
# `/openapi.json` 渲染抛 PydanticUserError。因此运行期必须可解析，同时 worker
# 任务路径（经 src.domains.mgmt.user.db → runtime.public）不得因缺 fastapi 崩掉：
# 顶层 try/except 导入，缺包时降级为 Any（仅 worker 场景，注解不参与业务）。
try:  # pragma: no cover - 主控有 fastapi；worker 缺包走降级分支
    from fastapi import Request
except ImportError:  # pragma: no cover - worker 无 web 框架
    Request = Any  # type: ignore[assignment,misc]

from src.kernel import db_registry
from src.kernel.issue_ident import card_stage_for_new_issue
from src.kernel.log_dedupe import WindowDeduper
from src.kernel.task_states import TERMINAL_TASK_STATUSES


# QA round-8 O3（常量下沉）：用户面共享文案从 routes/chat.py 下沉到
# runtime 域公共层——routes 与 im 两侧同源引用，消除「IM handler 反向依赖路由模块」。
# 页名对齐导航实际标签（O1：现词表为「Workers 设备」，「Agent Runtimes」已不在导航）。
CHAT_ENGINE_UNAVAILABLE_REPLY = (
    "⚠️ 引擎查询失败或无可用引擎，请重试，或在「Workers 设备」页检查引擎接入"
)


def _rows(cur) -> list[dict[str, Any]]:
    cols = [d[0] for d in (cur.description or [])]
    return [dict(zip(cols, r)) for r in cur.fetchall()] if cols else []


def distributed_lock(name: str, ttl: int = 600):
    """跨进程串行锁（A8：其它域不得直连 runtime.engine.task_lock）。

    返回 `async with` 上下文，yield bool（False = 别的进程正持有，调用方自行跳过）。
    """
    from src.domains.runtime.engine.task_lock import run_with_distributed_lock
    return run_with_distributed_lock(name, ttl=ttl)


def reject_pull_credential(request, token: str, reason: str,
                           detail: dict | None = None) -> None:
    """Pull-credential 401/429 unified exit shared with the runtime auth chain
    (A9, QA 2026-12-08 r14: the install-pool endpoints used the same rta_
    bearer chain but their 401s bypassed the IP failure budget of #4347 and
    the credential reject ledger of #3878/#3751, splitting revocation
    semantics across two chains).

    Self-contained on public-side primitives only (read_one_any +
    auth_failure_budget + insight ledger) so mgmt installs can adopt it
    without importing runtime route internals. Budget summary + ledger row +
    429 when throttled, plain 401 otherwise -- same observable behaviour as
    runtime._reject_credential for the anonymous/badprefix/not-found paths;
    pull-specific reasons (wrong_type / host_disabled) are ledger labels and
    count toward the IP budget like any other credential failure.
    """
    from fastapi import HTTPException as _HX
    from fastapi.requests import Request as _Req
    _d = detail or {"code": 401, "message": "invalid runtime credential"}
    if not isinstance(request, _Req):
        raise _HX(status_code=401, detail=_d)
    from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate as _gate
    from src.domains.runtime.routes.runtime import (
        _auth_failure_key, _auth_throttled_exc, _client_ip)
    ip = _auth_failure_key(request)
    _banned = _gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned)
    import hashlib as _hl
    row = None
    hash8 = "badprefix"
    if token:
        if not token.startswith("rta_"):
            reason = "bad_prefix"
        else:
            h = _hl.sha256(token.encode()).hexdigest()
            hash8 = h[:8]
            row = read_one_any("runtime_credential_row_by_hash", (h,))
            if row and (row[3] or "") != "active":
                reason = "inactive" if reason in ("bad_prefix",) else reason
    fp = "none"
    _record = None
    ip_log = _client_ip(request)
    _path = request.url.path if request.url else ""
    method = (request.method or "").upper()
    try:
        from src.domains.insight.public import (
            clean_runtime_credential_ip as _cip,
            clean_runtime_credential_path as _cpath,
            record_runtime_credential_reject as _rec,
            token_fingerprint as _tfp)
        ip_log = _cip(ip_log)
        _path = _cpath(_path)
        fp = _tfp(token) if token else "none"
        _record = _rec
    except Exception as _ie:  # noqa: BLE001 - diagnostics must not change the 401
        log.debug(f"pull credential reject diagnostics unavailable: {_ie}")
    credential_id = int(row[0]) if row else 0
    credential_status = str(row[3] or "") if row else ""
    outcome = _gate.record_failure(ip, fp, _path)
    if outcome.log_line:
        log.warning(outcome.log_line + f" pull reason={reason} hash8={hash8}"
                    f" cred_id={credential_id} status={credential_status}")
    if _record is not None:
        try:
            _record(token=token, ip=ip_log, method=method, path=_path,
                    reason=reason, credential_id=credential_id,
                    credential_status=credential_status)
        except Exception as _le:  # noqa: BLE001
            log.debug(f"pull credential reject ledger skipped: {_le}")
    if outcome.retry_after:
        raise _auth_throttled_exc(outcome.retry_after)
    raise _HX(status_code=401, detail=_d)


def available() -> bool:
    """本域 lib 是否可用：**必须配置了本域自有 DSN**（`uses_own_dsn`）。

    收紧原因（架构审查 F2）：lib 写原语使用 MySQL 方言（`%s` / `ON DUPLICATE KEY` /
    `NOW()`）。若允许"复用进程库"的路径也返回可用，在 sqlite 后端（单实例/测试拓扑）
    开启 lib 开关会导致绑定参数错误。要求自有 DSN 后，lib 只在三库三机拓扑下生效，
    复用进程库时一律走调用方原有 SQL 兜底。
    """
    from src.kernel import db_registry
    return db_registry.uses_own_dsn("runtime")


def list_runtimes(org_id: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
    """运行时列表（mgmt 运行时页用）。"""
    sql = ("SELECT id, name, display_name, runtime_type, status, org_id, owner_id, repo_key, "
           "healthy, last_seen_at, spawn_fail_degraded_at, updated_at "
           "FROM agent_runtimes")
    args: list[Any] = []
    if org_id is not None:
        sql += " WHERE org_id=%s"
        args.append(org_id)
    sql += " ORDER BY id DESC LIMIT %s"
    args.append(int(limit))
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        return _rows(c)


_RUNTIME_COLS = (
    "id", "name", "display_name", "installed", "cli_path", "version", "healthy",
    "pip_package", "updated_at", "scope", "owner_id", "credential_id", "status",
    "last_seen_at", "local_skills", "skill_scan_result", "agent_tags", "host_name",
    "max_concurrent", "scene_tags", "alias", "worker_version", "org_id",
    "spawn_fail_degraded_at", "detached_from_scenes_at", "probe_spawn_fail_count",
    # /runtimes 详情需透出 DB 行 engine_uid（与 _rows_to_runtimes
    # r[26] 既有口径对齐；此前两路 SELECT 均缺列，出口恒空串）。
    "engine_uid",
    "model_alignment", "model_alignment_reason", "model_checked_at",
    "credential_uid",
    # 引擎级「是否参与广播」开关（1=参与，默认开）。补在队尾，既有下标不位移。
    "broadcast_enabled",
    "backend_reason",
)

RUNTIME_COL_INDEX = {name: idx for idx, name in enumerate(_RUNTIME_COLS)}


def list_runtimes_rows(scope: str | None = "global", owner_id: str = "") -> list[tuple]:
    """与 mgmt 侧原 SELECT 完全同列序的行集（供灰度切换时零差异比对）。"""
    cols = ", ".join(_RUNTIME_COLS)
    if scope is None:
        sql = f"SELECT {cols} FROM agent_runtimes ORDER BY name"
        args: tuple = ()
    else:
        sql = (f"SELECT {cols} FROM agent_runtimes "
               f"WHERE scope=%s AND (owner_id=%s OR owner_id='') ORDER BY name")
        args = (scope, owner_id)
    with db_registry.cursor("runtime") as c:
        c.execute(sql, args)
        return [tuple(r) for r in c.fetchall()]


def get_runtime(runtime_id: int) -> dict[str, Any]:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT * FROM agent_runtimes WHERE id=%s", (runtime_id,))
        rows = _rows(c)
        return rows[0] if rows else {}


# 沙箱台账 / 任务表归 runtime（configs/table_ownership.json）。A11 收敛单源：不再回退 mgmt
# （mgmt 仅为历史落库位置；回退会把吊销门禁/流控的活性判据建立在陈旧/异域数据上）。
_SANDBOX_TABLE_DOMAINS = ("runtime",)


def _as_int(value) -> int:
    """脏值（None/空串/非数字）按 0 计的整型归一（计数口径共用，Issue #4814）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _fetch_sandbox_table(sql: str, params=()) -> tuple[list[tuple], str]:
    """读沙箱台账/任务表——runtime 单源（A11）。返回 (rows, 命中域)。

    ``grape_t_cloud_sandboxes`` 与 ``agent_tasks`` 均归 runtime（table_ownership.json）；
    迁移期已结束，不再按 1146 回退 mgmt。历史落库位置的回退读语义由 route 层 #3527 读桥
    ``_fetch_across_domains`` 单独承载，本判据层（吊销门禁/流控/清扫）与它解耦，只认
    owner 域。runtime 表不存在时 1146 原样抛出（判据不能建立在异域数据上）。
    """
    with db_registry.cursor_for("runtime") as c:
        c.execute(sql, params)
        return list(c.fetchall() or []), "runtime"


def sandbox_freshness(observed_at: str = "", worker_online: bool | None = None) -> str:
    """Return fresh/stale/unknown from observation + optional Worker liveness."""
    if worker_online is False:
        return "unknown"
    import os
    from datetime import datetime, timezone
    _raw = str(observed_at or "").strip()
    if not _raw:
        return "unknown"
    try:
        _dt = datetime.fromisoformat(_raw.replace("Z", "+00:00"))
        if _dt.tzinfo is None:
            _dt = _dt.replace(tzinfo=timezone.utc)
        _age = max(0.0, (datetime.now(timezone.utc) - _dt).total_seconds())
    except Exception:
        return "unknown"
    _fresh = max(10, int(os.environ.get("SANDBOX_FRESH_SECONDS", "90") or "90"))
    _stale = max(_fresh, int(os.environ.get("SANDBOX_STALE_SECONDS", "600") or "600"))
    if _age <= _fresh:
        return "fresh"
    if _age <= _stale:
        return "stale"
    return "unknown"


def cloud_sandboxes_for_provider(provider_id: str, page: int = 1, page_size: int = 20,
                                state: str = "", q: str = "") -> dict:
    """Admin 全局 Worker 详情：分页列出某 Provider 的沙箱台账（runtime 单源）。

    只读；不做 reconcile 写副作用。返回字段足够运营判断：沙箱、模板、引擎、状态、
    创建/续租时间、任务、仓库、最后错误。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        return {"total": 0, "page": 1, "page_size": page_size, "sandboxes": []}
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    base_where = "WHERE provider_id=?"
    base_params: list = [pid]
    q = (q or "").strip()
    if q:
        like = f"%{q}%"
        base_where += (" AND (sandbox_id LIKE ? OR task_id LIKE ? OR template_name LIKE ? "
                       "OR template_id LIKE ? OR engine_type LIKE ? OR origin_job_id LIKE ?)")
        base_params.extend([like] * 6)
    where = base_where
    params = list(base_params)
    if state:
        where += " AND state=?"
        params.append(str(state))
    with db_registry.cursor_for("runtime") as c:
        c.execute(f"SELECT COUNT(*) FROM grape_t_cloud_sandboxes {where}", tuple(params))
        total = int((c.fetchone() or [0])[0] or 0)
        # 状态摘要按整 Provider 统计，不受当前 state 过滤影响
        c.execute("SELECT state, COUNT(*) FROM grape_t_cloud_sandboxes " + base_where +
                  " GROUP BY state", tuple(base_params))
        counts = {str(r[0] or ''): int(r[1] or 0) for r in (c.fetchall() or [])}
        offset = (page - 1) * page_size
        c.execute(
            "SELECT sandbox_id, template_id, template_name, engine_type, state, "
            "created_at, last_refresh_at, task_id, repo_key, last_error, provider_id, "
            "desired_state, observed_at, worker_id, generation, origin_kind, origin_job_id "
            f"FROM grape_t_cloud_sandboxes {where} "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            tuple(params + [page_size, offset]))
        cols = ("sandbox_id", "template_id", "template_name", "engine_type", "state",
                "created_at", "last_refresh_at", "task_id", "repo_key", "last_error",
                "provider_id", "desired_state", "observed_at", "worker_id", "generation",
                "origin_kind", "origin_job_id")
        rows = [dict(zip(cols, r)) for r in (c.fetchall() or [])]
    _worker_online = None
    try:
        from src.domains.mgmt.public import sandbox_provider_credential_ids
        _cid = int((sandbox_provider_credential_ids([pid]) or {}).get(pid) or 0)
        if _cid:
            _seen = ""
            for _cr in (list_runtime_credentials() or []):
                if int(_cr.get("id") or 0) == _cid:
                    _seen = str(_cr.get("last_seen_at") or "")
                    break
            if _seen:
                import datetime as _dt
                _age = (_dt.datetime.now(_dt.timezone.utc) -
                        _dt.datetime.fromisoformat(_seen.replace("Z", "+00:00"))).total_seconds()
                _worker_online = _age <= 90
    except Exception:
        _worker_online = None
    for _r in rows:
        _obs = str(_r.get("observed_at") or "")
        _r["observed_state"] = _r.get("state") or ""
        _r["freshness"] = sandbox_freshness(_obs, _worker_online) if _obs else "unknown"
        _r["generation"] = int(_r.get("generation") or 0)
        _r["terminal"] = _r["observed_state"] in ("killed", "lost")
    return {"total": total, "page": page, "page_size": page_size,
            "counts": counts, "sandboxes": rows}


def cloud_sandboxes_active_count(provider_ids) -> int:
    """给定 provider id 列表里**真正活跃**的沙箱数（活性三态判据，Issue #4453 S-C2）。

    原实现在名为 cloud_sandboxes_active_count_by_cred 的具名查询里用子查询读 mgmt 的
    sandbox_provider_config，三库拓扑下跨库执行必失败。现在拆成：mgmt 出 provider 列表，
    本域按列表计数。

    判据（此前只数 ``state IN ('creating','running')``，只看状态不看活性——egress 断言
    失败/worker 被杀留下的僵尸行会永久堵死凭据吊销，Issue #4453 触发案例）：

    =======================================  ==========================  ==========
    台账行情形                                判据                         结论
    =======================================  ==========================  ==========
    有 task_id 且任务行存在                   任务状态非终态                活（精确）
    有 task_id 但任务行不存在 / 无 task_id    last_refresh_at 在窗口内      活；超窗=僵尸
    last_refresh_at 为空/格式异常             —                            僵尸（宁可放过）
    =======================================  ==========================  ==========

    判活用租约是否被续期，不用「没有连接」——CubeSandbox 是常驻 microVM，零客户端也活着，
    平台不暴露会话连接数。cutoff 用 Python 生成的 ISO 串做**字符串比较**（台账格式统一为
    ``…T…+00:00``），不依赖 SQL 时间函数，SQLite/MySQL 同构。

    红线 X1：任务终态只在 runtime 域内查（agent_tasks 归 runtime），无跨库 JOIN、
    无子查询回 mgmt。
    """
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return 0
    rows, _dom = _cloud_sandbox_open_rows(keys)
    if not rows:
        return 0
    live, _stale = _partition_sandbox_rows(rows, _active_window_s())
    return len(live)


def runtime_info_provider_id(runtime_info) -> str:
    """``agent_runtimes.runtime_info`` → provider_id（空/坏 JSON/非对象 → ""）。

    provider 锚的**唯一解析实现**：认领容量闸、容量快照、在途占位统计共用
    （Issue #4814），禁止各处再写一份 json 解析。
    """
    if not runtime_info:
        return ""
    try:
        data = json.loads(runtime_info) if isinstance(runtime_info, str) else runtime_info
    except Exception:  # noqa: BLE001 - 坏 JSON 视为无锚
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("provider_id") or "").strip()


def runtime_info_platform(runtime_info) -> str:
    """``agent_runtimes.runtime_info`` → platform（空/坏 JSON/非对象 → ""）。

    platform 的**唯一解析实现**：运行时注册回显、云任务平台判定、沙箱上下文与
    孤儿回收共用，禁止各处再写一份 json 解析。接受已解析的 dict，避免调用方
    为取其它字段先解析后再重复解析。
    """
    if not runtime_info:
        return ""
    try:
        data = json.loads(runtime_info) if isinstance(runtime_info, str) else runtime_info
    except Exception:  # noqa: BLE001 - 坏 JSON 视为无平台名
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("platform") or "").strip()


#「已认领、尚未建箱」的任务状态（认领写入 runtime_id 之后的窗口，）
_INFLIGHT_TASK_STATES = ("dispatched", "running")


def _cloud_engine_ids_of(provider_ids) -> list:
    """provider → 其关联云引擎 id 列表（runtime_info.provider_id 锚匹配）。

    锚在 JSON 串里，跨库（MySQL/SQLite）不做 JSON 函数下推，取云引擎行后在
    Python 侧用 ``runtime_info_provider_id`` 单点判定。云引擎行数量级很小。
    """
    keys = {str(x) for x in (provider_ids or []) if str(x or "").strip()}
    if not keys:
        return []
    try:
        raw, _dom = _fetch_sandbox_table(
            "SELECT id, runtime_info FROM agent_runtimes WHERE runtime_type='cloud'")
    except Exception as _e:  # noqa: BLE001 - 引擎行不可读 → 无在途口径（调用方按 fail-open）
        log.warning(f"cloud sandbox inflight: engine rows failed: {_e}")
        raise
    out = []
    for rid, rinfo in raw or []:
        if runtime_info_provider_id(rinfo) in keys:
            out.append(rid)
    return out


def _ledger_task_ids(provider_ids) -> set:
    """台账里已出现的 task_id 集合（任何状态都算「已进入建箱流程」）。"""
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return set()
    ph = ",".join(["?"] * len(keys))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT task_id FROM grape_t_cloud_sandboxes WHERE provider_id IN ({ph}) "
        f"AND task_id!=''", tuple(keys))
    return {str(r[0]).strip() for r in (raw or []) if r and str(r[0] or "").strip()}


def cloud_sandbox_inflight_claims(provider_ids, exclude_task_ids=()) -> int:
    """provider 下**已认领但台账尚无行**的在途任务数（Issue #4814 Required-1）。

    认领只把 ``agent_tasks.status`` 置 dispatched/running 并写 ``runtime_id``，
    沙箱台账行要等 cloud_worker 建箱才出现。只数台账 active 时，同一 provider 的
    第二个引擎在窗口内仍读到 active<max 并认领 → 后到者被执行层 throttle 判 failed
    （provider max=1、双云引擎的现场症状）。故按「provider 关联引擎上状态为
    dispatched/running、且台账无任何对应行」的任务计一次占位。

    ``exclude_task_ids``：执行层预检查自身任务时须排除自己（自己已在 running、
    台账行尚未上报，否则会把自己算成占位并把自己 throttle 回队）。
    """
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return 0
    excl = {str(x) for x in (exclude_task_ids or []) if str(x or "").strip()}
    engine_ids = _cloud_engine_ids_of(keys)
    if not engine_ids:
        return 0
    ph = ",".join(["?"] * len(engine_ids))
    states = ",".join(["?"] * len(_INFLIGHT_TASK_STATES))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT id FROM agent_tasks WHERE status IN ({states}) "
        f"AND runtime_id IN ({ph})",
        tuple(_INFLIGHT_TASK_STATES) + tuple(engine_ids))
    task_ids = {str(r[0]).strip() for r in (raw or []) if r and str(r[0] or "").strip()}
    task_ids -= excl
    if not task_ids:
        return 0
    return len(task_ids - _ledger_task_ids(keys))


def cloud_sandbox_inflight_claims_by_provider(provider_ids) -> dict:
    """批量版 ``cloud_sandbox_inflight_claims``：``{provider_id: 在途占位数}``。

    判据与单 provider 版本**同一实现**（云引擎锚 ``runtime_info.provider_id``；
    在途 = ``agent_tasks`` 状态 dispatched/running 且台账无任何对应 task 行），
    只是把三类事实各查一次后在 Python 侧按 provider 归并，供管理台列表一次拿全：
      1) 云引擎行（id → provider）；
      2) 这些引擎上的在途任务（task_id → provider）；
      3) 台账已出现的 task_id（按 provider 分组，用于排除）。
    读失败保持 fail-open：返回已算出的部分（调用方不得把「读不到」当占满）。
    """
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return {}
    key_set = set(keys)
    out = {k: 0 for k in keys}
    raw, _dom = _fetch_sandbox_table(
        "SELECT id, runtime_info FROM agent_runtimes WHERE runtime_type='cloud'")
    engine_provider = {}
    for rid, rinfo in raw or []:
        pid = runtime_info_provider_id(rinfo)
        if pid in key_set:
            engine_provider[rid] = pid
    if not engine_provider:
        return out
    ph = ",".join(["?"] * len(engine_provider))
    states = ",".join(["?"] * len(_INFLIGHT_TASK_STATES))
    raw_tasks, _dom = _fetch_sandbox_table(
        f"SELECT id, runtime_id FROM agent_tasks WHERE status IN ({states}) "
        f"AND runtime_id IN ({ph})",
        tuple(_INFLIGHT_TASK_STATES) + tuple(engine_provider))
    task_provider = {str(tid): engine_provider[rid]
                     for tid, rid in (raw_tasks or []) if rid in engine_provider}
    if not task_provider:
        return out
    ph2 = ",".join(["?"] * len(keys))
    raw_ledger, _dom = _fetch_sandbox_table(
        f"SELECT provider_id, task_id FROM grape_t_cloud_sandboxes "
        f"WHERE provider_id IN ({ph2}) AND task_id!=''", tuple(keys))
    ledger: dict = {}
    for pid, tid in raw_ledger or []:
        ledger.setdefault(str(pid), set()).add(str(tid))
    for tid, pid in task_provider.items():
        if tid not in (ledger.get(pid) or set()):
            out[pid] = out.get(pid, 0) + 1
    return out


def cloud_sandboxes_capacity_counts(provider_ids) -> dict:
    """批量 ``active`` 计数：``{provider_id: 台账活跃 + 在途认领占位}``。

    与 ``cloud_sandboxes_capacity_count`` 同判据：活性三态判定复用
    ``_partition_sandbox_rows``（唯一实现），在途占位复用
    ``cloud_sandbox_inflight_claims_by_provider``。区别只在于把 N 次逐 provider
    查询收敛成常数条批量查询（管理台列表 15s 刷新路径的 N+1 收敛点）。
    """
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return {}
    ph = ",".join(["?"] * len(keys))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT provider_id, id, sandbox_id, task_id, last_refresh_at, created_at "
        f"FROM grape_t_cloud_sandboxes WHERE provider_id IN ({ph}) "
        f"AND state IN ('creating','running')", tuple(keys))
    cols = ("provider_id", "id", "sandbox_id", "task_id", "last_refresh_at", "created_at")
    output = {k: 0 for k in keys}
    live, _stale = _partition_sandbox_rows(
        [dict(zip(cols, r)) for r in (raw or [])], _active_window_s())
    for r in live:
        pid = str(r.get("provider_id") or "")
        if pid in output:
            output[pid] = output.get(pid, 0) + 1
    try:
        inflight = cloud_sandbox_inflight_claims_by_provider(keys)
    except Exception as _e:  # noqa: BLE001 - 在途读失败按 0（不把读不到当占满）
        log.warning(f"cloud sandbox inflight batch count failed: {_e}")
        inflight = {}
    for pid in keys:
        output[pid] = int(output.get(pid, 0) or 0) + max(0, int(inflight.get(pid, 0) or 0))
    return output


def cloud_sandboxes_capacity_count(provider_ids, exclude_task_ids=()) -> int:
    """认领容量口径：台账活跃 + 在途认领占位（``exclude_task_ids`` 见上）。

    与 ``cloud_sandboxes_active_count`` 的分工：后者是**吊销/流控/列表**同源的
    「箱活性」口径（只数台账），本函数在其上叠加认领窗口占位，供认领准入、
    容量看板与流控接口的 ``at_capacity`` 使用（Issue #4814）。
    """
    keys = [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if not keys:
        return 0
    live = _as_int(cloud_sandboxes_active_count(keys))
    inflight = cloud_sandbox_inflight_claims(keys, exclude_task_ids=exclude_task_ids)
    return live + max(0, _as_int(inflight))


def sandbox_provider_capacity_snapshot(provider_ids=None) -> list[dict]:
    """provider 容量快照（Issue #4814 D）：``[{provider_id, platform, max, active, at_capacity}]``。

    .. note:: 消费状态（QA 第 6 轮 I2，2026-12-02）：原用户侧消费方（ops 看板
        ``sandbox_providers`` 段）已按运维视角收窄移除（F1 终裁），**当前无生产
        消费点**——保留供 admin 管理界面后续接入（登记于 PUBLIC_PRIMITIVES）。

    - ``max``：mgmt 域 provider 配置（``sandbox_provider_capacity_rows``，缺行 0=未配置）；
    - ``active``：``cloud_sandboxes_capacity_count``（台账活性三态 + 在途认领占位），
      与认领准入容量闸同源——看板若只数台账，会在「认领→建箱」窗口里显示有余量而
      准入已满（口径分叉）；
    - ``at_capacity``：``active >= max``（``max`` 未配置时恒 False —— fail-open 同认领闸）。

    单 provider 计数失败按 0 计（不把「读不到」画成「已满」，与流控路由口径一致）。
    """
    try:
        from src.domains.mgmt import public as _mgmt
        rows = _mgmt.sandbox_provider_capacity_rows(provider_ids)
    except Exception as _e:  # noqa: BLE001 - provider 配置不可读 → 返回空快照
        log.warning(f"sandbox_provider_capacity_snapshot: provider rows failed: {_e}")
        return []
    out: list[dict] = []
    for pid, platform, max_sb in rows or []:
        pid = str(pid or "")
        ledger_active = 0
        try:
            ledger_active = _as_int(cloud_sandboxes_active_count([pid]))
            inflight = cloud_sandbox_inflight_claims([pid])
            active = ledger_active + max(0, inflight)
        except Exception as _e:  # noqa: BLE001 - 计数失败按 0（不误报满）
            log.warning(f"sandbox_provider_capacity_snapshot: count failed for {pid}: {_e}")
            active = 0
            inflight = 0
        _max = int(max_sb or 0)
        out.append({
            "provider_id": pid,
            "platform": platform or "",
            "max": _max,
            "active": int(active or 0),
            "ledger_active": int(ledger_active or 0),
            "inflight_claims": int(inflight or 0),
            "at_capacity": bool(_max > 0 and int(active or 0) >= _max),
        })
    return out


def _active_window_s() -> int:
    """活着窗口（秒）——``CLOUD_SANDBOX_ACTIVE_WINDOW_S``，默认 1800。

    必须大于 worker 侧租约 TTL(900)+宽限(120)：worker 停止续租后平台箱最迟 ~1020s 已死，
    1800s 窗口放行吊销，方向一致不冲突。
    """
    try:
        import os as _os
        return max(1, int(_os.environ.get("CLOUD_SANDBOX_ACTIVE_WINDOW_S", "1800")))
    except Exception:  # noqa: BLE001 - 环境变量脏值按默认窗口处理
        return 1800


# 任务终态词表由 kernel 单一来源派生（与 kernel 判据同源，含 blocked）
_SANDBOX_TERMINAL_TASK_STATES = frozenset(TERMINAL_TASK_STATUSES)


def _cloud_sandbox_open_rows(provider_ids) -> tuple[list[dict[str, Any]], str]:
    """取给定 provider 下 state ∈ {creating,running} 的台账行（判据原始输入）。"""
    keys = [str(x) for x in (provider_ids or []) if x]
    if not keys:
        return [], _SANDBOX_TABLE_DOMAINS[0]
    ph = ",".join(["?"] * len(keys))
    raw, dom = _fetch_sandbox_table(
        f"SELECT id, sandbox_id, task_id, last_refresh_at, created_at "
        f"FROM grape_t_cloud_sandboxes WHERE provider_id IN ({ph}) "
        f"AND state IN ('creating','running')", tuple(keys))
    cols = ("id", "sandbox_id", "task_id", "last_refresh_at", "created_at")
    return [dict(zip(cols, r)) for r in raw], dom


def _task_status_map(task_ids) -> dict[str, str]:
    """task_id → status（runtime 域单源查询；X1：不跨库、不回 mgmt）。"""
    ids = [str(x) for x in (task_ids or []) if x]
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    raw, _dom = _fetch_sandbox_table(
        f"SELECT id, status FROM agent_tasks WHERE id IN ({ph})", tuple(ids))
    return {str(tid): str(status or "") for tid, status in raw}


def _partition_sandbox_rows(rows, window_s: int) -> tuple[list[dict], list[tuple[dict, str]]]:
    """把台账行分成 (活跃行, [(僵尸行, 原因)])——三态判据的唯一实现。

    活性判据的**唯一实现**：吊销门禁（S-C4）、流控（S-C6）、列表（S-C6）三处共用，
    禁止各处复制 SQL / 判据。
    """
    from datetime import datetime, timedelta, timezone

    rows = list(rows or [])
    if not rows:
        return [], []
    _window = max(1, int(window_s or 1800))
    _cutoff_dt = datetime.now(timezone.utc) - timedelta(seconds=_window)
    cutoff = _cutoff_dt.isoformat()
    _status = _task_status_map([r.get("task_id") or "" for r in rows])
    live: list[dict] = []
    stale: list[tuple[dict, str]] = []
    for r in rows:
        _tid = str(r.get("task_id") or "")
        if _tid and _tid in _status:
            _st = _status[_tid]
            if _st and _st not in _SANDBOX_TERMINAL_TASK_STATES:
                live.append(r)
            else:
                stale.append((r, f"task {_tid} terminal ({_st or 'unknown'})"))
            continue
        _lr = str(r.get("last_refresh_at") or "")
        if not _lr:
            stale.append((r, "last_refresh_at empty"))
            continue
        if len(_lr) < 19:
            stale.append((r, f"last_refresh_at malformed ({_lr[:32]})"))
            continue
        if _lr >= cutoff:
            live.append(r)
        else:
            stale.append((r, f"last_refresh_at {_lr} older than window {_window}s"))
    return live, stale


def reconcile_stale_cloud_sandboxes(provider_ids=None, window_s: int | None = None,
                                   full_scan: bool = False) -> dict[str, Any]:
    """懒清扫僵尸 `creating/running` 台账行（Issue #4453 S-C3）。

    「读即修正」：src 侧唯一触发点是吊销门禁（A1 整改后 GET 列表不再触发写
    副作用；流控经吊销门禁同链路），**不加定时 reaper**——多副本拓扑下定时器是
    重复写者。

    行为：
    - 僵尸行置 ``state='stale'`` + ``last_error='stale: <原因>'``；
    - **先 SELECT id 再 ``UPDATE … WHERE id=?``**（规避 MySQL 1093「不能在子查询里
      更新同一张表」）；
    - **不删行**（保留对账依据）、**不调平台**（吊销不 kill 平台箱，v3 裁定）。

    返回 ``{"scanned": N, "stale": M, "updated": K, "reasons": {...}}``。
    """
    # [QA-Info] 空列表显式跳过（返回 0 扫描）：吊销无绑定 provider 的凭据
    # 时调用方传 []，falsy 会滑进全量行扫描——幂等无害但语义是「全局 reconcile」，
    # 单凭据操作不应触发全表读。provider_ids=None 的全表扫描在 src 侧已无调用方
    # （A1 整改后唯一触发点是吊销门禁且恒传 _pids）——「误用即全局 UPDATE」的入口
    # 在此显式守卫：全表扫描必须显式传 full_scan=True（架构守护 Informational 2）。
    if provider_ids is not None and not provider_ids:
        return {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}
    if provider_ids is None and not full_scan:
        log.warning("reconcile_stale_cloud_sandboxes: full-table scan rejected "
                    "(provider_ids=None, full_scan not set) - returning no-op")
        return {"scanned": 0, "stale": 0, "updated": 0, "reasons": {}}
    rows, dom = (_cloud_sandbox_open_rows(provider_ids) if provider_ids
                 else _all_open_cloud_sandbox_rows())
    _live, _stale = _partition_sandbox_rows(
        rows, _active_window_s() if window_s is None else window_s)
    if not _stale:
        return {"scanned": len(rows), "stale": 0, "updated": 0, "reasons": {}}
    _reasons: dict[str, int] = {}
    _targets: list[tuple[Any, str]] = []
    for _row, _why in _stale:
        _rid = _row.get("id")
        if _rid is None or _rid == "":
            continue
        _targets.append((_rid, _why))
        _key = "task_terminal" if str(_why).startswith("task ") else (
            "last_refresh_at" if "last_refresh_at" in str(_why) else "unknown")
        _reasons[_key] = _reasons.get(_key, 0) + 1
    if not _targets:
        return {"scanned": len(rows), "stale": len(_stale), "updated": 0, "reasons": _reasons}
    updated = 0
    # A11：写只落 runtime owner 域（dom 已收敛为 "runtime"，显式硬编码单源，不随任何变量漂移）。
    with db_registry.cursor_for("runtime", write=True) as c:
        for _rid, _why in _targets:
            c.execute("UPDATE grape_t_cloud_sandboxes SET state='stale', last_error=? "
                      "WHERE id=? AND state IN ('creating','running')",
                      (f"stale: {_why}"[:200], _rid))
            try:
                updated += int(c.rowcount or 0)
            except Exception:  # noqa: BLE001 - 无 rowcount 视为已执行
                pass
    try:
        log.info(f"reconcile_stale_cloud_sandboxes: dom={dom} scanned={len(rows)} "
                 f"stale={len(_stale)} updated={updated} reasons={_reasons}")
    except Exception:  # noqa: BLE001 - 仅日志
        pass
    return {"scanned": len(rows), "stale": len(_stale), "updated": updated, "reasons": _reasons}


def _all_open_cloud_sandbox_rows() -> tuple[list[dict[str, Any]], str]:
    """全量取 state ∈ {creating,running} 的台账行（无 provider 过滤的 reconcile 用）。"""
    raw, dom = _fetch_sandbox_table(
        "SELECT id, sandbox_id, task_id, last_refresh_at, created_at "
        "FROM grape_t_cloud_sandboxes WHERE state IN ('creating','running')")
    cols = ("id", "sandbox_id", "task_id", "last_refresh_at", "created_at")
    return [dict(zip(cols, r)) for r in raw], dom


# ── 管理员杀箱收敛（runtime 域单一写者）────────────────────────────────────
# 平台箱被 Worker 杀掉后，控制面必须立刻把台账与任务收敛到终态；否则只能等
# sandbox_orphan_sweep 的 120s 宽限 + 15min 轮询兜底（的兜底路径），
# 期间列表仍显示 running、任务仍占槽。mgmt 不得直写 runtime 表，只能经本模块。

def cloud_sandbox_kill_target(sandbox_id: str) -> dict[str, Any] | None:
    """Admin kill 前置只读：按 sandbox_id 取 runtime 台账行（不存在 → None）。

    只给路由做「箱不存在 → 404 且不建 job」的 fail-fast，不产生写副作用；
    读取只碰 runtime 自有库，不跨域查 mgmt 的 provider/任务表。
    """
    sid = str(sandbox_id or "").strip()
    if not sid:
        return None
    with db_registry.cursor_for("runtime") as c:
        c.execute("SELECT id, sandbox_id, state, task_id, provider_id, repo_key "
                  "FROM grape_t_cloud_sandboxes WHERE sandbox_id=? LIMIT 1", (sid,))
        row = c.fetchone()
    if not row:
        return None
    return {"id": row[0], "sandbox_id": row[1], "state": str(row[2] or ""),
            "task_id": str(row[3] or ""), "provider_id": str(row[4] or ""),
            "repo_key": str(row[5] or "")}


def converge_admin_sandbox_kill(sandbox_id: str, *, actor: str = "",
                                reason: str = "admin_killed") -> dict[str, Any]:
    """管理员杀箱成功后的控制面收敛（runtime 自有库，幂等）。

    调用时机：Worker 已回报 ``killed``（平台箱确实销毁或确认已不存在）。

    行为：
    - 台账 ``state != 'killed'`` → 置 ``killed``；``terminal_reason``（列存在时）、
      ``tombstone_at`` / ``last_refresh_at`` / ``observed_at`` 按现有列写终态时间戳；
      ``desired_state='killed'``、``generation+1``（列存在时）压制迟到的旧代次上报；
    - 关联 ``agent_tasks`` 仍处于 ``dispatched/running`` → ``failed``（与 sweeper
      desync 同口径：exit_code=-1 + completed_at + errors/result_text 说明 admin kill），
      不再需要 sweeper 的 120s 宽限 + 15min 轮询来判 desync；
    - 幂等：台账已 killed **且**任务已终态/无任务 → ``already=True``，不报错；
      只有部分写命中（如台账已 killed、任务仍 running）时 ``already=False``；
    - 箱不存在 → ``{"status": "not_found"}``（行不存在不是异常，404 语义由路由决定）。

    返回 JSON 友好 dict：
      status / sandbox_id / sandbox_state / task_id / task_state /
      task_converged / applied / already / reason / actor / updated_at
    """
    from datetime import datetime, timezone

    from src.kernel.ddl_safety import table_columns
    from src.kernel.sandbox_orphan import DESYNC_TASK_STATES

    sid = str(sandbox_id or "").strip()
    _reason = str(reason or "admin_killed")[:32]
    _actor = str(actor or "")[:191]
    _now = datetime.now(timezone.utc).isoformat()
    out: dict[str, Any] = {
        "status": "killed", "sandbox_id": sid, "sandbox_state": "",
        "task_id": "", "task_state": "", "task_converged": False,
        "applied": False, "already": False, "reason": _reason,
        "actor": _actor, "updated_at": _now,
    }
    if not sid:
        out["status"] = "not_found"
        out["sandbox_state"] = "not_found"
        return out
    with db_registry.cursor_for("runtime", write=True) as c:
        c.execute("SELECT id, state, task_id FROM grape_t_cloud_sandboxes "
                  "WHERE sandbox_id=? LIMIT 1", (sid,))
        row = c.fetchone()
        if not row:
            out["status"] = "not_found"
            out["sandbox_state"] = "not_found"
            return out
        _rid, _state, _tid = row[0], str(row[1] or ""), str(row[2] or "")
        out["sandbox_state"] = _state or "unknown"
        out["task_id"] = _tid
        _applied = False
        if _state != "killed":
            # 可选列按实际库形态探测（旧库没有 terminal_reason / tombstone_at，
            # 不能在 SQL 里硬写；与 migration 的列集合解耦）。
            _cols = {str(x) for x in table_columns(c, "grape_t_cloud_sandboxes")}
            _sets = ["state='killed'"]
            _params: list[Any] = []
            if "terminal_reason" in _cols:
                _sets.append("terminal_reason=?")
                _params.append(_reason)
            if "tombstone_at" in _cols:
                _sets.append("tombstone_at=?")
                _params.append(_now)
            if "last_refresh_at" in _cols:
                _sets.append("last_refresh_at=?")
                _params.append(_now)
            if "observed_at" in _cols:
                _sets.append("observed_at=?")
                _params.append(_now)
            if "desired_state" in _cols:
                _sets.append("desired_state='killed'")
            if "generation" in _cols:
                _sets.append("generation=COALESCE(generation,0)+1")
            if "updated_at" in _cols:
                _sets.append("updated_at=?")
                _params.append(_now)
            _params.append(_rid)
            c.execute(f"UPDATE grape_t_cloud_sandboxes SET {', '.join(_sets)} "
                      "WHERE id=? AND state<>'killed'", tuple(_params))
            _applied = int(getattr(c, "rowcount", 0) or 0) > 0
            if _applied:
                out["sandbox_state"] = "killed"
            else:
                # 并发：另一条收敛/worker 上报先写了 killed —— 读回真实状态。
                c.execute("SELECT state FROM grape_t_cloud_sandboxes WHERE id=?", (_rid,))
                _after = c.fetchone()
                out["sandbox_state"] = str((_after[0] if _after else _state) or "")
        # 任务收敛：只写 dispatched/running（sweeper desync 的判定集合，同源）。
        if _tid:
            c.execute("SELECT status FROM agent_tasks WHERE id=? LIMIT 1", (_tid,))
            _trow = c.fetchone()
            _tstate = str((_trow[0] if _trow else "") or "")
            if _tstate in DESYNC_TASK_STATES:
                _txt = (f"admin killed sandbox {sid} (reason={_reason}"
                        + (f", actor={_actor}" if _actor else "") + ")")
                _ph = ",".join(["?"] * len(DESYNC_TASK_STATES))
                c.execute(
                    "UPDATE agent_tasks SET status='failed', exit_code=-1, "
                    "completed_at=?, errors=?, result_text=? "
                    f"WHERE id=? AND status IN ({_ph})",
                    (_now, _txt[:2000], _txt[:2000], _tid)
                    + tuple(sorted(DESYNC_TASK_STATES)))
                _task_applied = int(getattr(c, "rowcount", 0) or 0) > 0
                out["task_converged"] = _task_applied
                _applied = _applied or _task_applied
                if _task_applied:
                    _tstate = "failed"
                else:
                    # 并发：任务刚完成/刚被 sweeper 收敛 —— 读回真实终态。
                    c.execute("SELECT status FROM agent_tasks WHERE id=?", (_tid,))
                    _tafter = c.fetchone()
                    _tstate = str((_tafter[0] if _tafter else "") or "")
            out["task_state"] = _tstate
        out["applied"] = _applied
        out["already"] = not _applied
    if _applied:
        log.info(f"converge_admin_sandbox_kill: applied sandbox={sid} "
                 f"reason={_reason} actor={_actor or '-'} "
                 f"sandbox_state={out['sandbox_state']} task_state={out['task_state']}")
    else:
        log.info(f"converge_admin_sandbox_kill: already sandbox={sid} "
                 f"sandbox_state={out['sandbox_state']} task_state={out['task_state']}")
    return out


def list_runtime_uid_rows() -> list[tuple]:
    """engine_uid 回填/校验用：id, credential_id, name, scope, owner_id, host_name, engine_uid。

    原来散在 src/api/db_setup.py 的启动期回填里直查本表；lib 模式下 SQL 只留 owner 域一份。
    """
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, credential_id, name, scope, owner_id, host_name, engine_uid "
                  "FROM agent_runtimes ORDER BY id")
        return [tuple(r) for r in c.fetchall()]


def set_runtime_engine_uid(runtime_id: int, engine_uid: str | None) -> int:
    """写单个运行时的 engine_uid（None/'' = 置空）。返回影响行数。"""
    val = engine_uid or None
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE agent_runtimes SET engine_uid=%s WHERE id=%s", (val, runtime_id))
        return int(c.rowcount or 0)


def list_runtime_name_rows() -> list[tuple]:
    """id, 展示名, name —— 引擎别名迁移/展示映射用。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, COALESCE(display_name, name), name FROM agent_runtimes ORDER BY id")
        return [tuple(r) for r in c.fetchall()]


def list_runtime_id_uid_rows() -> list[tuple]:
    """id, engine_uid —— uid 唯一性校验与批量回填用。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, engine_uid FROM agent_runtimes ORDER BY id")
        return [tuple(r) for r in c.fetchall()]


def runtime_cred_rows_by_engine_uids(engine_uids) -> list[tuple]:
    """按 engine_uid 精确匹配取 engine_uid, id, credential_id —— 自动编排的引擎校验用。"""
    keys = [str(u) for u in (engine_uids or []) if u]
    if not keys:
        return []
    ph = ",".join(["%s"] * len(keys))
    with db_registry.cursor("runtime") as c:
        c.execute(f"SELECT engine_uid, id, credential_id FROM agent_runtimes "
                  f"WHERE engine_uid IN ({ph})", tuple(keys))
        return [tuple(r) for r in c.fetchall()]


def rename_runtime_engine_uid(old_uid: str, new_uid: str, cursor: Any = None) -> int:
    """把一个 engine_uid 的所有运行时改名为新 uid（引擎重命名级联）。返回影响行数。

    cursor 传入即复用调用方事务（迁移/注册链路：行 uid 与引用轨道必须同一事务同一连接，
    自开连接在三库拓扑下看不到调用方未提交的行、唯一索引冲突时只会静默失败）；
    不传则由本域自有 DSN 写并提交。
    """
    if cursor is not None:
        cursor.execute("UPDATE agent_runtimes SET engine_uid=? WHERE engine_uid=?",
                       (new_uid, old_uid))
        return int(cursor.rowcount or 0)
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE agent_runtimes SET engine_uid=%s WHERE engine_uid=%s", (new_uid, old_uid))
        return int(c.rowcount or 0)


def runtime_rebase_row(runtime_id: int, cursor: Any = None) -> tuple:
    """credential_id, name, scope, owner_id, host_name, engine_uid —— uid 重算需要原始行。

    cursor 传入即复用调用方连接（重算的读与随后的 uid 改绑必须看到同一份未提交状态）；
    不传则走本域自有 DSN。
    """
    sql = ("SELECT credential_id, name, scope, owner_id, host_name, engine_uid "
           "FROM agent_runtimes WHERE id=")
    if cursor is not None:
        row = cursor.execute(sql + "?", (runtime_id,)).fetchone()
        return tuple(row) if row else ()
    with db_registry.cursor("runtime") as c:
        c.execute(sql + "%s", (runtime_id,))
        row = c.fetchone()
        return tuple(row) if row else ()


def runtime_uid_of(runtime_id: int) -> str:
    """单个运行时的 engine_uid（缺省空串）—— 追踪打点用。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT COALESCE(engine_uid,'') FROM agent_runtimes WHERE id=%s", (runtime_id,))
        row = c.fetchone()
        return str(row[0] or "") if row else ""


def engine_provider_template(runtime_id: int) -> tuple:
    """runtime_id → (provider_id, engine_type, template_id)；读不到返回空三元组。

    A11：``agent_runtimes`` 归 runtime 域所有。原实现放在 mgmt.public 里用
    ``db_registry.cursor("runtime")`` 跨域直读，现下沉到本门面；mgmt 侧仅保留
    兼容委托，不再持有 runtime 连接。
    """
    try:
        _rid = int(runtime_id or 0)
    except (TypeError, ValueError):
        return ("", "", "")
    if _rid <= 0:
        return ("", "", "")
    try:
        with db_registry.cursor("runtime") as c:
            try:
                c.execute("SELECT COALESCE(provider_id,''), COALESCE(engine_type,''), "
                          "COALESCE(template_id,'') FROM agent_runtimes WHERE id=%s", (_rid,))
                row = c.fetchone()
            except Exception:
                row = None
            if not row:
                return ("", "", "")
            return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""))
    except Exception as e:  # noqa: BLE001
        log.warning(f"engine_provider_template probe failed (runtime={_rid}): {e}")
        return ("", "", "")


def task_stats(repo_key: str, since: str | None = None) -> dict[str, Any]:
    """任务聚合（insight 面板用；替代之前的跨库 JOIN/子查询）。"""
    sql = ("SELECT status, COUNT(*) AS n FROM agent_tasks WHERE repo_key=%s")
    args: list[Any] = [repo_key]
    if since:
        sql += " AND created_at >= %s"
        args.append(since)
    sql += " GROUP BY status"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        return {row["status"]: row["n"] for row in _rows(c)}


def mark_task_llm_blocked(task_id: str, *, reason: str, message: str,
                          hint: str = "", source: str = "",
                          engine_type: str = "", mode: str = "") -> str:
    """LLM 不可用时的任务级 blocked 标记（owner=runtime 域，不改 status/attempts）。

    与 llm_availability 的 ``grape.blocked_reason.v1`` 同形：claim/预检侧写一次，
    配置恢复后下一轮认领自动覆盖，不需要人工重置任务。幂等：同 reason 已存在则跳过。

    返回 ``"present" | "appended" | "updated" | "failed"``。
    """
    import json as _json
    from datetime import datetime as _dt, timezone as _tz
    from src.kernel.session_manager import db_lock as _db_lock, db as _db
    _err = {
        "error_code": "LLM_NOT_CONFIGURED",
        "blocked": True,
        "message": str(message or "")[:500],
        "blocked_reason": {
            "schema": "grape.blocked_reason.v1",
            "kind": "missing_config",
            "error_code": "LLM_NOT_CONFIGURED",
            "reason": str(reason or "no_user_credential"),
            "source": str(source or ""),
            "mode": str(mode or "user"),
            "engine_type": str(engine_type or ""),
            "retryable": True,
            "auto_recover": True,
            "action": "queue_wait",
            "message": str(message or "")[:500],
            "fix_hint": str(hint or "")[:500],
            "detected_at": _dt.now(_tz.utc).isoformat(),
        },
    }
    with _db_lock:
        c = _db.cursor()
        c.execute("SELECT errors FROM agent_tasks WHERE id=?", (str(task_id),))
        row = c.fetchone()
        if not row:
            return "failed"
        raw = row[0]
        try:
            errs = _json.loads(raw) if isinstance(raw, str) and raw.strip() else []
            if not isinstance(errs, list):
                errs = []
        except Exception:
            errs = []
        for e in errs:
            if isinstance(e, dict) and e.get("error_code") == "LLM_NOT_CONFIGURED":
                if (e.get("blocked_reason") or {}).get("reason") == _err["blocked_reason"]["reason"]:
                    return "present"
        out, replaced = [], False
        for e in errs:
            if isinstance(e, dict) and e.get("error_code") == "LLM_NOT_CONFIGURED":
                out.append(_err); replaced = True
            else:
                out.append(e)
        if not replaced:
            out.append(_err)
        if len(out) > 5:
            out = out[:1] + out[1:][-4:]
        c.execute("UPDATE agent_tasks SET errors=? WHERE id=?",
                  (_json.dumps(out, ensure_ascii=False), str(task_id)))
        _db.commit()
    return "updated" if replaced else "appended"


def append_task_message(task_id: str, actor: str, content: str,
                        msg_type: str = "message", idempotency_key: str = "") -> dict[str, Any]:
    """写：追加一条任务消息。

    task_messages 现有列：id/task_id/seq/type/tool/content/input_json/output/created_at/actor，
    没有幂等键列，因此去重按 (task_id, actor, type, content) 判断；后续 P3 可加 idempotency_key 列。
    """
    with db_registry.domain_lock("runtime"):
        with db_registry.cursor("runtime") as c:
            c.execute("SELECT id FROM task_messages WHERE task_id=%s AND actor=%s "
                      "AND type=%s AND content=%s LIMIT 1",
                      (task_id, actor, msg_type, content))
            hit = c.fetchone()
            if hit:
                return {"ok": True, "deduped": True, "id": hit[0]}
            c.execute("SELECT COALESCE(MAX(seq),0)+1 FROM task_messages WHERE task_id=%s", (task_id,))
            row = c.fetchone()
            seq = (row[0] if row else 1) or 1
            c.execute("INSERT INTO task_messages (task_id, seq, type, content, actor) "
                      "VALUES (%s,%s,%s,%s,%s)",
                      (task_id, seq, msg_type, content, actor))
            return {"ok": True, "deduped": False, "id": getattr(c, "lastrowid", None), "seq": seq}


_CRED_COLS = ("id", "name", "device_name", "scope", "owner_id", "owner_name",
              "status", "last_seen_at", "last_ip", "repo_key", "org_id", "spec",
              "cred_type", "platform", "max_concurrent")


def credential_ids_any() -> list[tuple]:
    """凭据 `(id, status)` 窄列读取（任意拓扑）。

    告警收敛等场景只需判"这个设备还存在吗"，不必拉 `list_credential_rows()` 的整行
    （含 `spec` 密文）。列序固定 `(id, status)`。
    """
    with _any_cursor() as c:
        c.execute("SELECT id, status FROM runtime_credentials")
        return [tuple(r) for r in c.fetchall()]


def list_credential_rows() -> list[tuple]:
    """runtime_credentials 全量行（列序与 mgmt._build_cred_map 原查询一致）。

    只返回**密文/元数据列**（spec 为密文结构），解密仍由调用方负责，
    lib 不接触明文凭据。
    """
    cols = ", ".join(_CRED_COLS)
    with _any_cursor() as c:
        c.execute(f"SELECT {cols} FROM runtime_credentials")
        return [tuple(r) for r in c.fetchall()]


def list_user_credential_rows(owner_name: str) -> list[tuple]:
    """某属主的 scope='user' 凭据行（列序与 list_credential_rows 一致）。"""
    owner = str(owner_name or "").strip()
    if not owner:
        return []
    cols = ", ".join(_CRED_COLS)
    with _any_cursor() as c:
        c.execute(f"SELECT {cols} FROM runtime_credentials "
                  "WHERE scope='user' AND owner_name=?", (owner,))
        return [tuple(r) for r in c.fetchall()]


def latest_task_for_event(event_seq: int) -> tuple | None:
    """事件对应的最近一条任务（id, status, runtime_id, exit_code, started_at,
    completed_at, result_text, skill）；无则 None。与 mgmt feedback 原查询同列序。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, status, runtime_id, exit_code, started_at, completed_at, "
                  "result_text, skill FROM agent_tasks WHERE event_seq=%s "
                  "ORDER BY created_at DESC LIMIT 1", (event_seq,))
        row = c.fetchone()
        return tuple(row) if row else None


def latest_task_id_for_event(event_seq) -> str:
    """事件最近一条任务的 task id（跨域只读口，供互斥提示用）；无则空串。"""
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        return ""
    if _seq <= 0:
        return ""
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT id FROM agent_tasks WHERE event_seq=? "
                "ORDER BY created_at DESC LIMIT 1", (_seq,))
            row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception as e:  # noqa: BLE001 - 提示读取失败不阻断互斥判定
        log.warning(f"latest_task_id_for_event failed seq={_seq}: {e}")
        return ""


def task_brief(task_id: int) -> tuple | None:
    """任务摘要（event_seq, agent_type, skill, runtime_id, repo_key）；无则 None。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT event_seq, agent_type, skill, runtime_id, repo_key "
                  "FROM agent_tasks WHERE id=%s LIMIT 1", (task_id,))
        row = c.fetchone()
        return tuple(row) if row else None


def task_workspace_brief(task_id: str, repo_key: str = "") -> dict[str, Any] | None:
    """任务隔离工作区 + 提交绑定视图（跨域只读口，Issue #6158）。

    返回 commit_binding_view 的统一口径（workspace_id/task_sha/head_ref/base_ref +
    runtime_binding 根因/恢复路径）；任务不存在返回 None。``repo_key`` 非空时做
    调用方仓库作用域校验，不匹配返回 None（不泄露存在性）。
    """
    from src.kernel.repo_key import repo_key_casefold

    with _any_cursor() as c:
        c.execute("SELECT repo_key, issue_id, agent_type FROM agent_tasks "
                  "WHERE id=? LIMIT 1", (task_id,))
        row = c.fetchone()
    if not row:
        return None
    _rk, _issue_id, _agent = str(row[0] or ""), str(row[1] or ""), str(row[2] or "")
    if repo_key and repo_key_casefold(_rk) != repo_key_casefold(repo_key):
        return None
    from src.domains.runtime.engine.commit_binding import commit_binding_view

    view = commit_binding_view(
        task_id, repo_key=_rk, issue_id=_issue_id, agent_type=_agent)
    view["repo_key"] = _rk
    return view


def issue_brief(repo_key: str, issue_number) -> dict[str, Any] | None:
    """单 Issue 基础信息（跨域只读口，供 mgmt 组织编排使用）。"""
    num = native_issue_number(issue_number)
    with _any_cursor() as c:
        c.execute(
            "SELECT id, repo_key, issue_number, title, task_description, status, stage, "
            "scene_id, parent_issue_number, vcs_exists, vcs_checked_at FROM issue "
            "WHERE repo_key=? AND issue_number=? ORDER BY id LIMIT 1",
            (repo_key, num),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "id": int(row[0] or 0),
        "repo_key": str(row[1] or ""),
        "issue_number": native_issue_number(row[2]),
        "title": str(row[3] or ""),
        "task_description": str(row[4] or ""),
        "status": str(row[5] or ""),
        "stage": str(row[6] or ""),
        "scene_id": str(row[7] or ""),
        "parent_issue_number": native_issue_number(row[8]),
        # 平台台账与 VCS 侧存在性快照。跨域调用方据此判定
        # 「平台有、VCS 无」的同步缺口，不必自行读 issue 表。
        "vcs_exists": bool(row[9]) if row[9] is not None else True,
        "vcs_checked_at": str(row[10] or ""),
    }


def issue_brief_many(repo_key: str, issue_numbers) -> dict[int, dict[str, Any]]:
    """批量版 ``issue_brief``：一次查询返回 ``{issue_number: brief}``。

    组织下派收口每轮要读一批子 Issue 的状态；逐条读在目标数增长时把跨域往返
    拉成线性。缺失的编号不出现在结果里，调用方按空 dict 处理。
    """
    nums: list[int] = []
    for n in issue_numbers or ():
        num = native_issue_number(n)
        if num:
            nums.append(int(num))
    if not nums:
        return {}
    nums = sorted(set(nums))
    placeholders = ",".join("?" for _ in nums)
    with _any_cursor() as c:
        c.execute(
            "SELECT id, repo_key, issue_number, title, task_description, status, stage, "
            "scene_id, parent_issue_number, vcs_exists, vcs_checked_at FROM issue "
            f"WHERE repo_key=? AND issue_number IN ({placeholders}) ORDER BY id",
            (repo_key, *nums),
        )
        rows = c.fetchall()
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        num = int(native_issue_number(row[2]) or 0)
        if not num:
            continue
        out[num] = {
            "id": int(row[0] or 0),
            "repo_key": str(row[1] or ""),
            "issue_number": num,
            "title": str(row[3] or ""),
            "task_description": str(row[4] or ""),
            "status": str(row[5] or ""),
            "stage": str(row[6] or ""),
            "scene_id": str(row[7] or ""),
            "parent_issue_number": native_issue_number(row[8]),
            "vcs_exists": bool(row[9]) if row[9] is not None else True,
            "vcs_checked_at": str(row[10] or ""),
        }
    return out


def recent_issues(repo_key: str, limit: int = 100) -> list[dict[str, Any]]:
    """某仓库最近 Issue（跨域只读口，供组织上下文渲染）。"""
    limit = max(1, min(int(limit or 100), 500))
    with _any_cursor() as c:
        c.execute(
            "SELECT issue_number, title, task_description, status, stage, created_at "
            "FROM issue WHERE repo_key=? ORDER BY issue_number DESC LIMIT ?",
            (repo_key, limit),
        )
        rows = c.fetchall()
    return [
        {
            "issue_number": native_issue_number(r[0]),
            "title": str(r[1] or ""),
            "description": str(r[2] or ""),
            "status": str(r[3] or ""),
            "stage": str(r[4] or ""),
            "created_at": str(r[5] or ""),
        }
        for r in rows
    ]


def latest_task_status(repo_key: str, issue_id: str) -> str:
    """某 Issue 最新 agent_task 状态；无任务返回空串。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT status FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id)),
        )
        row = c.fetchone()
    return str(row[0] or "") if row else ""


def has_completed_task(repo_key: str, issue_id: str, agent_type: str) -> bool:
    """某 Issue 是否已有指定 agent_type 的 completed 任务（收口证据，不看最新）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? AND status='completed' LIMIT 1",
            (repo_key, str(issue_id), str(agent_type)),
        )
        return c.fetchone() is not None


def latest_agent_task_status(repo_key: str, issue_id: str, agent_type: str) -> str:
    """某 Issue 指定 agent_type 的最新任务状态；无任务返回空串。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT status FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id), str(agent_type)),
        )
        row = c.fetchone()
    return str(row[0] or "") if row else ""


def latest_task_result(repo_key: str, issue_id: str) -> str:
    """某 Issue 最新 agent_task 的 result_text（只读，用于 PR 证据兜底）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT result_text FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id)),
        )
        row = c.fetchone()
    return str(row[0] or "") if row else ""


def latest_task_meta(repo_key: str, issue_id: str) -> dict[str, Any]:
    """某 Issue 最新 agent_task 的状态/类型/事件序号/完成时间；无任务返回空 dict。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT status, agent_type, event_seq, completed_at, created_at "
            "FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo_key, str(issue_id)),
        )
        row = c.fetchone()
    if not row:
        return {}
    return {"status": str(row[0] or ""), "agent_type": str(row[1] or ""),
            "event_seq": int(row[2] or 0), "completed_at": str(row[3] or ""),
            "created_at": str(row[4] or "")}


def latest_event_brief(repo_key: str, issue_id: str) -> dict[str, Any] | None:
    """某 Issue 最新事件（seq/event_type/status/result）。

    系统留痕行（重派/停滞/阻塞）不是执行载体，按 MAX(seq) 选中会顶替原节点真实
    状态（QA #5402 F-2）；这里与 `pipeline_status.is_system_trace_event` 同口径排除。
    """
    from src.domains.runtime.pipeline_status import SYSTEM_TRACE_EVENT_TYPES
    _trace = tuple(SYSTEM_TRACE_EVENT_TYPES)
    _trace_ph = ",".join("?" for _ in _trace)
    with _any_cursor() as c:
        c.execute(
            "SELECT seq, event_type, status, result FROM events "
            "WHERE repo_key=? AND issue_id=? "
            f"AND event_type NOT IN ({_trace_ph}) "
            "ORDER BY seq DESC LIMIT 1",
            (repo_key, str(issue_id), *_trace),
        )
        row = c.fetchone()
    if not row:
        return None
    return {
        "seq": int(row[0] or 0),
        "event_type": str(row[1] or ""),
        "status": str(row[2] or ""),
        "result": str(row[3] or ""),
    }


def event_payload(seq: int) -> dict[str, Any] | None:
    """按 seq 取事件 payload（跨域只读口）。"""
    with _any_cursor() as c:
        c.execute("SELECT payload FROM events WHERE seq=? LIMIT 1", (int(seq),))
        row = c.fetchone()
    if not row or not row[0]:
        return None
    try:
        data = json.loads(row[0])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def event_routing_payload(seq: int) -> dict[str, Any] | None:
    """按 seq 取事件的路由字段（repo_key / issue_id / payload），跨域只读口（Issue #4375）。

    `event_payload` 只返回 payload；auto-advance 回滚还需要事件归属（repo_key/issue_id）
    才能定位并回退 `issue.stage`，故补这条具名查询。payload 按 JSON 解析为 dict；
    无该 seq / payload 为空 / 非 dict（非法 JSON、数组等）→ 返回 None，由调用方短路。
    """
    row = read_one_any("event_routing_payload", (int(seq),))
    if not row:
        return None
    repo_key, issue_id, payload_raw = row[0] or "", row[1] or "", row[2] or ""
    payload = None
    if payload_raw:
        try:
            _parsed = json.loads(payload_raw)
        except Exception:
            _parsed = None
        payload = _parsed if isinstance(_parsed, dict) else None
    return {"repo_key": str(repo_key), "issue_id": str(issue_id), "payload": payload}


def has_inflight_repo(repo_key: str) -> bool:
    """某仓库是否仍有在途任务（解绑/迁移前守卫）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? "
            "AND status IN ('queued','dispatched','running','pending_self_report') LIMIT 1",
            (repo_key,),
        )
        return bool(c.fetchone())


def has_inflight(repo_key: str, issue_id: str) -> bool:
    """Issue 是否还有在途任务/事件（避免把正在重试的目标误判失败）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND status IN ('pending','queued','dispatched','running') LIMIT 1",
            (repo_key, str(issue_id)),
        )
        if c.fetchone():
            return True
        c.execute(
            "SELECT 1 FROM events WHERE repo_key=? AND issue_id=? "
            "AND status IN ('queued','running') LIMIT 1",
            (repo_key, str(issue_id)),
        )
        return bool(c.fetchone())


def cancel_inflight_tasks(repo_key: str, issue_id: str) -> int:
    """取消某 Issue 在途任务（跨域写；返回影响行数）。"""
    with _any_cursor(write=True) as c:
        c.execute(
            "UPDATE agent_tasks SET status='cancelled' WHERE repo_key=? AND issue_id=? "
            "AND status IN ('queued','dispatched','running')",
            (repo_key, str(issue_id)),
        )
        return int(c.rowcount or 0)


def inflight_tasks(repo_key: str, issue_id: str) -> list[tuple]:
    """某 Issue 在途任务 (id, event_seq)，供跨域取消/重试使用。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT id, event_seq FROM agent_tasks WHERE repo_key=? AND issue_id=? "
            "AND status IN ('queued','dispatched','running')",
            (repo_key, str(issue_id)),
        )
        return [tuple(r) for r in c.fetchall()]


def clear_event_active_guard(repo_key: str, issue_id: str) -> int:
    """清某 Issue 的活跃事件守卫（跨域写；返回影响行数）。"""
    with _any_cursor(write=True) as c:
        c.execute(
            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=?",
            (repo_key, str(issue_id)),
        )
        return int(c.rowcount or 0)

# 相关技能候选池大小：热度前 N 进打分池（与 mgmt 路由 _RELATED_POOL_SIZE 同值；
# 全库技能 ~10² 量级，300 覆盖全部活跃技能。QA B2：裸数字须具名+来源）。
_SKILL_RELATED_POOL_SIZE = 300

_SKILL_DETAIL_COLS = ("id", "skill_name", "display_name", "description", "agent_type",
                      "skill_path", "file_path", "scope", "owner_id", "content_hash")


def get_skill_by_id(skill_id: int) -> dict[str, Any] | None:
    """按主键取启用中的 skill（与 mgmt.user.db.get_skill_by_id 同字段同语义）。"""
    if not skill_id:
        return None
    cols = ", ".join(_SKILL_DETAIL_COLS)
    with db_registry.cursor("runtime") as c:
        c.execute(f"SELECT {cols} FROM skill WHERE id=%s AND is_active=1", (int(skill_id),))
        row = c.fetchone()
        if not row:
            return None
        return {
            "id": row[0], "skill_name": row[1], "display_name": row[2] or row[1],
            "description": row[3] or "", "agent_type": row[4] or "",
            "skill_path": row[5] or row[1], "file_path": row[6] or "",
            "scope": row[7] or "official", "owner_id": row[8] or "",
            "content_hash": row[9] or "",
        }


def get_skill_content_hash(skill_name: str, scope: str = "official") -> tuple[int, str, str]:
    """返回 (id, content_hash, file_path)；id=0 表示不存在（与 mgmt 侧同语义）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, content_hash, file_path FROM skill "
                  "WHERE skill_name=%s AND scope=%s LIMIT 1", (skill_name, scope))
        row = c.fetchone()
        if not row:
            return (0, "", "")
        return (row[0], row[1] or "", row[2] or "")


def count_skills(active_only: bool = True) -> int:
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT COUNT(*) FROM skill" + (" WHERE is_active=1" if active_only else ""))
        return int(c.fetchone()[0])


def aggregate_counts() -> dict[str, dict[str, int]]:
    """events / agent_tasks / agent_runtimes 按 status 的计数（供 insight 看板）。"""
    out: dict[str, dict[str, int]] = {}
    with db_registry.cursor("runtime") as c:
        for key, table in (("events_by_status", "events"),
                           ("tasks_by_status", "agent_tasks"),
                           ("runtimes_by_status", "agent_runtimes")):
            try:
                c.execute(f"SELECT status, COUNT(*) FROM {table} GROUP BY status")
                out[key] = {(r[0] or ""): r[1] for r in c.fetchall()}
            except Exception:  # noqa: BLE001
                out[key] = {}
    return out


_REPO_CRED_COLS = ("id", "repo_key", "cred_type", "value", "updated_at")


def list_repo_credentials(repo_key: str = "") -> list[tuple]:
    """仓库凭据行（只返回密文 value 列，解密归调用方）。

    表归 **insight**（不是 runtime）：SQL 在该域 public 一份，本函数只做转发。
    """
    from src.domains.insight import public as _insight_cred

    return _insight_cred.list_repo_credential_rows(repo_key)


_EC_COLS = ("id", "runtime_id", "tag", "max_concurrent", "priority", "enabled",
            "created_at", "updated_at")
_ASK_COLS = ("id", "scope", "repo_key", "agent_type", "issue_num", "file_path", "status",
             "source_seq", "created_by", "created_at", "obs_key", "content_hash", "updated_at",
             "source", "archived", "description", "name", "org_id")


def has_engine_capability(runtime_id: int) -> bool:
    """该引擎是否有能力记录（mgmt 侧用 SELECT 1 判定）。"""
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1", (int(runtime_id),))
        return c.fetchone() is not None


def list_engine_capabilities(runtime_id: int, enabled_only: bool = False) -> list[tuple]:
    """引擎能力行（id, tag, priority, enabled），按 tag 排序。"""
    sql = "SELECT id, tag, priority, enabled FROM engine_capabilities WHERE runtime_id=?"
    if enabled_only:
        sql += " AND enabled=1"
    sql += " ORDER BY tag"
    with _any_cursor() as c:
        c.execute(sql, (int(runtime_id),))
        return [tuple(r) for r in c.fetchall()]


def list_engine_tags(runtime_id: int, enabled_only: bool = True) -> list[str]:
    """引擎能力标签列表（mgmt 展示/校验用）。"""
    return [r[1] for r in list_engine_capabilities(runtime_id, enabled_only)]


_EVENT_COLS = {
    "seq", "repo_key", "issue_id", "event_type", "agent_type", "title", "summary", "actor",
    "status", "created_at", "started_at", "completed_at", "runtime", "skill", "exit_code",
    "duration", "entity_type", "org_id", "source", "result", "scene_id", "payload",
    "agent_logs", "structured_output", "idempotency_key", "failure_info",
}


def _check_select(select: str) -> str:
    """允许 `列, 列` 或 `COUNT(*)` / `SUM(列)` / `列, COUNT(*)` 形式，其余拒绝。"""
    parts = [p.strip() for p in select.split(",") if p.strip()]
    if not parts:
        raise ValueError("select 不能为空")
    for part in parts:
        upper = part.upper()
        if upper == "COUNT(*)":
            continue
        if upper.startswith("SUM(") and upper.endswith(")"):
            col = part[4:-1].strip()
            if col not in _EVENT_COLS:
                raise ValueError(f"SUM 列 '{col}' 不在 events 允许列表内")
            continue
        if " AS " in upper:
            col = part.split(" ", 1)[0].strip()
            if col not in _EVENT_COLS:
                raise ValueError(f"列 '{col}' 不在 events 允许列表内")
            continue
        if part not in _EVENT_COLS:
            raise ValueError(f"列 '{part}' 不在 events 允许列表内")
    return select


def _check_where(where: str) -> None:
    low = where.lower()
    for bad in (";", "--", "/*", "*/"):
        if bad in where:
            raise ValueError("where 片段不得包含分号或注释")
    if " from " in low or " join " in low:
        raise ValueError("where 片段不得包含子查询表引用")


def query_events(select: str, where: str = "", params: tuple = (), order_by: str = "",
                 limit: int = 0, offset: int = 0) -> list[tuple]:
    """events 受控查询：列/表达式白名单 + where 片段校验。

    **占位符必须用 `?`**：lib 连接走 mysql_compat 的方言翻译，`%s` 会被当作字面百分号
    转义掉（实测报 `not all arguments converted during string formatting`）。
    """
    _check_select(select)
    if where:
        _check_where(where)
    sql = f"SELECT {select} FROM events"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return [tuple(r) for r in c.fetchall()]


def group_events(by: str, where: str = "", params: tuple = (),
                 order_by: str = "", limit: int = 0) -> list[tuple]:
    """按列分组计数：返回 [(组值..., 计数)]。

    `by` 只允许白名单列（可用逗号分隔多列），不接受表达式。
    """
    cols = [c.strip() for c in by.split(",") if c.strip()]
    if not cols:
        raise ValueError("by 不能为空")
    for col in cols:
        if col not in _EVENT_COLS:
            raise ValueError(f"分组列 '{col}' 不在 events 允许列表内")
    if where:
        _check_where(where)
    sql = f"SELECT {', '.join(cols)}, COUNT(*) FROM events"
    if where:
        sql += f" WHERE {where}"
    sql += f" GROUP BY {', '.join(cols)}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return [tuple(r) for r in c.fetchall()]


def count_events(where: str = "", params: tuple = ()) -> int:
    rows = query_events("COUNT(*)", where, params)
    return int(rows[0][0]) if rows else 0


def get_autopilot_execution(exec_id: int) -> tuple | None:
    """取自动化执行行 (task_id, findings_json, result, status)；不存在返回 None。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT task_id, findings_json, result, status "
                  "FROM autopilot_executions WHERE id=%s", (int(exec_id),))
        row = c.fetchone()
        return tuple(row) if row else None


def upsert_engine_capability(runtime_id: int, tag: str, priority: int = 50,
                             max_concurrent: int = 1, enabled: int = 1) -> None:
    """写入/更新引擎能力（幂等 UPSERT，供跨域写补偿重放）。

    可移植两段式（UPDATE → rowcount==0 → INSERT）：原实现是 MySQL 专用
    `ON DUPLICATE KEY UPDATE ... VALUES(x)`，在 sqlite 下非法；两段式覆盖同样的三列，
    语义等价且不依赖方言，两条拓扑共用。
    """
    rid, tg = int(runtime_id), tag
    mc, pri, en = int(max_concurrent), int(priority), int(enabled)
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE engine_capabilities SET max_concurrent=?, priority=?, enabled=?, "
            "updated_at=datetime('now') WHERE runtime_id=? AND tag=?", (mc, pri, en, rid, tg))
        if not int(getattr(cur, "rowcount", 0) or 0):
            c.execute(
                "INSERT INTO engine_capabilities "
                "(runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
                "VALUES (?,?,?,?,?,datetime('now'),datetime('now'))",
                (rid, tg, mc, pri, en))



def update_engine_capability(runtime_id: int, tag: str, priority: int, enabled: int) -> int:
    """更新引擎能力优先级/启用态，返回受影响行数（0 = 不存在，供 404 判定）。"""
    with _any_cursor(write=True) as c:
        c.execute("UPDATE engine_capabilities SET priority=?, enabled=?, updated_at=datetime('now') "
                  "WHERE runtime_id=? AND tag=?",
                  (int(priority), int(enabled), int(runtime_id), tag))
        return int(c.rowcount or 0)


def delete_engine_capability(runtime_id: int, tag: str | None = None) -> int:
    """删除引擎能力（tag 为空则删该引擎全部），返回受影响行数；天然幂等。"""
    with _any_cursor(write=True) as c:
        if tag:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag=?",
                      (int(runtime_id), tag))
        else:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=?", (int(runtime_id),))
        return int(c.rowcount or 0)


def role_tag_domain() -> tuple:
    """角色值域单一来源：`('all', <短角色名...>)`（不含 engine:/scene:/scope: 派生行）。

    管理台、settings 单标签接口与角色行统计共用，避免各处硬编码字面量后再分叉
    （架构守护 M3）。
    """
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES
    return ("all",) + tuple(sorted(KNOWN_AGENT_ROLES))


def role_caps_inventory(runtime_ids: list | None = None) -> dict:
    """每台引擎的角色行统计 {rid: {"total": n, "enabled": m}}。

    - **只数角色值域行**（`all` 与短角色名，来源 `role_tag_domain()`）。冒号派生行不计；
      值域外的平铺行同样不计 —— 否则会出现「卡片显示已停用、实际仍可派发」的假阳性
      （架构守护 M4：判定口径必须与派发守卫一致）。
    - `runtime_ids` 给定时只统计这些引擎（列表接口按当前页 id 传参，避免无 WHERE 全表
      聚合，架构守护 M2）。
    供管理台区分「从未配置角色」(total=0) 与「角色全部停用」(total>0 且 enabled=0)。
    """
    domain = list(role_tag_domain())
    in_tags = ",".join("?" * len(domain))
    sql = ("SELECT runtime_id, COUNT(*), SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) "
           f"FROM engine_capabilities WHERE tag IN ({in_tags})")
    params: list = list(domain)
    if runtime_ids is not None:
        ids = [int(i) for i in runtime_ids if i]
        if not ids:
            return {}
        sql += f" AND runtime_id IN ({','.join('?' * len(ids))})"
        params.extend(ids)
    sql += " GROUP BY runtime_id"
    from src.kernel.otel import feature_span
    _n_ids = 0 if runtime_ids is None else len(runtime_ids)
    with feature_span("runtime.role_caps_inventory", {"runtimes": _n_ids}), _any_cursor() as c:
        rows = c.execute(sql, tuple(params)).fetchall()
    out: dict = {}
    for r in rows or []:
        try:
            out[int(r[0])] = {"total": int(r[1] or 0), "enabled": int(r[2] or 0)}
        except Exception as e:  # noqa: BLE001 - 脏行不影响整表，但必须留痕
            log.warning(f"role_caps_inventory: skipping malformed row (runtime_id={r[0]!r}): {e}")
            continue
    return out


def engine_cap_tag_exists(runtime_id, tag: str) -> bool:
    """该引擎是否存在指定标签行（含 enabled=0）。mgmt 的守卫用它把 404 判定提前。"""
    with _any_cursor() as c:
        row = c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND tag=? LIMIT 1",
                        (int(runtime_id or 0), str(tag))).fetchone()
    return bool(row)


def removing_leaves_no_role(runtime_id: int, tag: str) -> bool:
    """删除/禁用该 tag 后，该引擎是否一个角色行都不剩（`all` 与已知角色都算角色行）。

    供写接口在保存前做「至少保留一个角色」判定：空角色行在 Issue #3396 之后是
    fail-closed（A7），引擎会变成任何角色都不可调度，必须阻止用户手工造成这种状态。
    派生行（engine:/scene:/scope:）不计。
    """
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES

    _tag = (tag or "").strip().lower()
    with _any_cursor() as c:
        rows = c.execute(
            "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1",
            (int(runtime_id),)).fetchall()
    remaining = []
    for (t,) in rows:
        _t = str(t or "").strip().lower()
        if not _t:
            continue
        if _t == _tag:
            continue
        if _t == "all" or _t in KNOWN_AGENT_ROLES:
            remaining.append(_t)
    return not remaining


def acquire_channel_lease(lease_key: str, token: str, owner: str = "",
                        ttl_seconds: int = 60) -> bool:
    """抢占渠道租约（CAS + 过期回收），可重放。

    条件：租约为空、已过期，或本来就属于自己（同 token 重入）。
    行不存在时插入（并发插入由 lease_key 主键保证只有一方成功）。
    """
    # 表归 mgmt：租约 CAS 原语在该域 public（任意拓扑，单库回落进程库）
    from src.domains.mgmt import public as _mgmt_lease

    return bool(_mgmt_lease.acquire_channel_lease(lease_key, token, owner, ttl_seconds))


def release_channel_lease(lease_key: str, token: str) -> bool:
    """释放租约：仅当 token 匹配时清空（幂等：已释放则返回 False）。"""
    from src.domains.mgmt import public as _mgmt_lease

    return bool(_mgmt_lease.release_channel_lease(lease_key, token))


def heartbeat_instance(instance_id: str, hostname: str = "", ip: str = "",
                       im_enabled: int = 1) -> None:
    """实例心跳 UPSERT（`grape_im_instance` 为 runtime 基表）。

    时间列统一存 UTC 字符串 "%Y-%m-%d %H:%M:%S"（与 outbox / bot_lease 口径一致），
    用原生 MySQL `ON DUPLICATE KEY UPDATE`，不依赖方言翻译层。
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO grape_im_instance "
                  "(instance_id, hostname, ip, joined_at, last_heartbeat, im_enabled) "
                  "VALUES (%s, %s, %s, %s, %s, %s) "
                  "ON DUPLICATE KEY UPDATE hostname=VALUES(hostname), ip=VALUES(ip), "
                  "last_heartbeat=VALUES(last_heartbeat), im_enabled=VALUES(im_enabled)",
                  (instance_id, hostname, ip, now, now, int(im_enabled)))


def list_active_instances(timeout_s: float = 45.0) -> list[str]:
    """列出 timeout 秒内仍有心跳的 instance_id（用于判断谁在活跃持有租约）。"""
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=float(timeout_s))).strftime("%Y-%m-%d %H:%M:%S")
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT instance_id FROM grape_im_instance "
                  "WHERE last_heartbeat >= %s AND im_enabled=1 ORDER BY instance_id", (cutoff,))
        return [r[0] for r in c.fetchall()]


def release_all_leases(pairs: list[tuple[str, str]]) -> int:
    """批量释放：pairs 为 [(lease_key, token)]，返回实际释放条数。"""
    released = 0
    for lease_key, token in pairs or []:
        if release_channel_lease(lease_key, token):
            released += 1
    return released


def renew_channel_lease(lease_key: str, token: str, owner: str = "", ttl_seconds: int = 60,
                        expected_token: str | None = None) -> bool:
    """IM 渠道租约续约（CAS 语义，可重放）。

    仅当 `lease_token` 为空或等于 `expected_token` 时才写入，避免抢掉别人的租约。
    返回是否成功写入。
    """
    from datetime import datetime, timedelta, timezone

    from src.domains.mgmt import public as _mgmt_lease

    return bool(_mgmt_lease.renew_channel_lease(lease_key, token, owner, ttl_seconds,
                                                expected_token))


# ---------- 会话/任务写原语（P3-5g：mgmt / insight 进程写 runtime 基表） ----------
# 账号删除级联的四张表（表名/语句只在本模块，调用方不可传入表名或拼接 SQL）

_USER_PURGE_PLAN: tuple[tuple[str, str], ...] = (
    ("agent_tasks", "user_purge_agent_tasks"),
    ("chat_agent_session", "user_purge_chat_agent_session"),
    ("chat_conversations", "user_purge_chat_conversations"),
    ("issue", "user_purge_issue"),
)


def purge_user_rows(user_id: str, cursor: Any = None) -> dict[str, int]:
    """账号删除级联：按 user_id 一并清理 runtime 域业务数据。

    覆盖 agent_tasks / chat_agent_session / chat_conversations / issue 四表。原实现是
    mgmt 侧在同一事务里逐表 DELETE —— 拆成四条意图会丢"一起删"的语义，故做成一个原语。

    任意拓扑：
      - 自有 DSN → `_any_tx()` 真事务（四表同生共死，不再逐条 autocommit）；
      - 单库/测试拓扑且调用方传入游标 → **复用调用方游标与事务**（账号匿名化在
        mgmt 事务里"一起提交/回滚"，不提前 commit 架空调用方 rollback）；
      - 单库/测试拓扑未传游标 → 进程库 + `db_lock`，由本原语提交。
    """
    uid = str(user_id)
    out: dict[str, int] = {}

    def _run(c: Any) -> None:
        for table, name in _USER_PURGE_PLAN:
            c.execute(_any_sql(name), (uid,))
            out[table] = int(getattr(c, "rowcount", 0) or 0)

    if db_registry.uses_own_dsn("runtime"):
        with _any_tx() as c:
            _run(c)
        return out
    if cursor is not None:
        _run(cursor)
        return out
    with _any_cursor(write=True) as c:
        _run(c)
    return out


def delete_chat_conversations(im_channel_id: str = "") -> int:
    """按 IM 渠道清空 chat 会话（换绑 / 解绑清理）。"""
    if not im_channel_id:
        return 0
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM chat_conversations WHERE im_channel_id=%s", (im_channel_id,))
        return int(c.rowcount or 0)


def delete_vod_conversations(agent_session_ids: list[str] | None = None,
                             repo_key: str = "") -> int:
    """删 VOD 会话：按 agent_session_id 列表，或按某 repo 的 vod 会话（二者择一）。"""
    with db_registry.cursor("runtime") as c:
        if agent_session_ids:
            ids = [str(i) for i in agent_session_ids if str(i)]
            if not ids:
                return 0
            ph = ",".join(["%s"] * len(ids))
            c.execute(f"DELETE FROM vod_conversations WHERE agent_session_id IN ({ph})", tuple(ids))
        elif repo_key:
            c.execute("DELETE FROM vod_conversations WHERE agent_session_id IN "
                      "(SELECT id FROM devops_agent_session WHERE repo_key=%s AND agent_type='vod')",
                      (repo_key,))
        else:
            return 0
        return int(c.rowcount or 0)


def detach_agent_sessions(runtime_ids: list[int] | None = None) -> int:
    """把引用被删/被换引擎的 agent 会话摘绑（runtime_id=0）。"""
    rids = [int(r) for r in (runtime_ids or [])]
    if not rids:
        return 0
    ph = ",".join(["%s"] * len(rids))
    with db_registry.cursor("runtime") as c:
        c.execute(f"UPDATE devops_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                  tuple(rids))
        return int(c.rowcount or 0)


def clear_agent_session_runtime(repo_key: str, agent_type: str) -> int:
    """清掉某仓库某 agent 的 runtime_session_id（重开会话用）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE devops_agent_session SET runtime_session_id='' "
                  "WHERE repo_key=%s AND agent_type=%s", (repo_key, agent_type))
        return int(c.rowcount or 0)


def stamp_task_traces(pairs: list[tuple]) -> int:
    """批量补写 agent_tasks 的 trace_id / pipeline_trace_id（insight 回填，幂等）。

    pairs: [(task_id, trace_id, pipeline_trace_id), ...]
    """
    if not pairs:
        return 0
    done = 0
    with db_registry.cursor("runtime") as c:
        for tid, tid_trace, ptrace in pairs:
            try:
                c.execute("UPDATE agent_tasks SET trace_id=%s, pipeline_trace_id=%s WHERE id=%s",
                          (tid_trace, ptrace, str(tid)))
                done += int(c.rowcount or 0)
            except Exception as _e:
                log.debug(f"src/domains/runtime/public/__init__.py best-effort skipped: {_e}")
                continue
    return done


# ---------- 杂项写原语（P3-5h：mgmt 进程写 runtime 基表） ----------

def mark_detach_rebound(scene_row_id: int, node_tag: str, rebound_at: str) -> int:
    """把某场景节点的解绑审计行标记为已重建（只动未标过的行）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE scene_engine_detach_log SET rebound_at=%s "
                  "WHERE scene_row_id=%s AND node_tag=%s "
                  "AND (rebound_at='' OR rebound_at IS NULL)",
                  (rebound_at, int(scene_row_id), node_tag))
        return int(c.rowcount or 0)


def delete_autopilot_executions(task_id: int) -> int:
    """删除某巡检任务的执行记录。"""
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM autopilot_executions WHERE task_id=%s", (int(task_id),))
        return int(c.rowcount or 0)


def set_autopilot_findings(exec_id: int, findings_json: str) -> int:
    """回写某次巡检的 findings_json（确认标记/派发号）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE autopilot_executions SET findings_json=%s WHERE id=%s",
                  (findings_json, int(exec_id)))
        return int(c.rowcount or 0)


def set_repo_im_notifications(auto_impl_enabled: int, notify_enabled: int) -> int:
    """更新通知偏好（原 SQL 无 WHERE，整表更新 —— 与原实现一致）。"""
    with _any_cursor(write=True) as c:
        c.execute("UPDATE repo_im_group_binding SET auto_impl_enabled=?, notify_enabled=?",
                  (int(auto_impl_enabled), int(notify_enabled)))
        return int(c.rowcount or 0)


def notify_repo_group(repo_key: str, kind: str, text: str, **kwargs):
    """向仓库 IM 群推送一条通知（Issue #7037：跨域调用走本契约口）。"""
    from src.domains.runtime.im.notify import notify_repo_group as _impl
    return _impl(repo_key, kind, text, **kwargs)


_ACTION_FILTER_WRITABLE = {"allow", "actor", "require_changes", "block_changes",
                           "handle_side_effect", "priority", "enabled"}


def add_event_action_filter(fields: dict[str, Any], created_at: str) -> int:
    """新增事件过滤规则，返回新行 id（调用方的 409 去重在读侧完成）。

    W2：表归 mgmt 域，lib 可用时委托 mgmt public 写函数。
    """
    from src.domains.mgmt import public as _mgmt_af

    payload = dict(fields or {})
    payload["updated_at"] = created_at
    return int(_mgmt_af.add_event_action_filter_row(payload, created_at))


def update_event_action_filter(rule_id: int, fields: dict[str, Any], updated_at: str) -> int:
    """按白名单列更新事件过滤规则；返回受影响行数（0 = 不存在，供 404 判定）。

    W2：表归 mgmt 域，lib 可用时委托 mgmt public 写函数。
    """
    unknown = [k for k in fields if k not in _ACTION_FILTER_WRITABLE]
    if unknown:
        raise ValueError(f"column(s) {unknown} not writable through runtime lib")
    from src.domains.mgmt import public as _mgmt_af

    data = {k: v for k, v in fields.items() if k in _ACTION_FILTER_WRITABLE}
    return int(_mgmt_af.update_event_action_filter_row(rule_id, data, updated_at))


def delete_event_action_filter(rule_id: int) -> int:
    """删除规则（W2：表归 mgmt，lib 可用时委托 mgmt public 写函数）。"""
    from src.domains.mgmt import public as _mgmt_af

    return int(_mgmt_af.delete_event_action_filter_row(rule_id))


# ---------- 技能写原语（P3-5f：mgmt 进程写 runtime 基表 skill） ----------

def update_skill_content(skill_id: int, content_hash: str, file_path: str = "") -> int:
    """更新技能内容哈希（惰性：file_path 为空则只改 hash）。"""
    with db_registry.cursor("runtime") as c:
        if file_path:
            c.execute("UPDATE skill SET content_hash=%s, file_path=%s WHERE id=%s",
                      (content_hash, file_path, int(skill_id)))
        else:
            c.execute("UPDATE skill SET content_hash=%s WHERE id=%s",
                      (content_hash, int(skill_id)))
        return int(c.rowcount or 0)


def update_skill_obs(skill_id: int, object_key: str, display_name: str, agent_type: str,
                     description: str, category_id: str, updated_by: str,
                     content_hash: str) -> int:
    """OBS 同步后更新技能元数据（与原 SQL 同列集，updated_at=NOW()）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE skill SET file_path=%s, display_name=%s, agent_type=%s, "
                  "description=%s, category_id=%s, updated_by=%s, is_active=1, "
                  "content_hash=%s, updated_at=NOW() WHERE id=%s",
                  (object_key, display_name, agent_type, description, category_id,
                   updated_by, content_hash, int(skill_id)))
        return int(c.rowcount or 0)


def update_skill_category_tags(skill_id: int, cat_l1_id: int = 0, cat_l2_id: int = 0,
                               tags: str = "") -> int:
    """写入技能的一/二级分类与标签（Issue #2761；tags 为 JSON 字符串）。

    走任意拓扑具名写语句：三库（自有 DSN）与单库/测试拓扑都可用。
    """
    return exec_any("skill_category_tags_update",
                    (int(cat_l1_id or 0), int(cat_l2_id or 0), tags or "",
                     int(skill_id)))


def insert_skill(skill_name: str, display_name: str, description: str, agent_type: str,
                 file_path: str, scope: str, owner_id: str, created_by: str,
                 updated_by: str, category_id: str = "", content_hash: str = "") -> int:
    """新建技能行（OBS 路径），返回新行 id。"""
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO skill (skill_name, display_name, description, agent_type, "
                  "file_path, scope, owner_id, created_by, updated_by, is_active, "
                  "category_id, content_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s)",
                  (skill_name, display_name, description, agent_type, file_path, scope,
                   owner_id, created_by, updated_by, category_id, content_hash))
        return int(c.lastrowid or 0)


def create_skill_row(skill_name: str, description: str, agent_type: str, scope: str,
                     owner_id: str, created_by: str) -> int:
    """幂等建技能行（skill_path=skill_name），返回 1=新建 / 0=已存在。"""
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT IGNORE INTO skill (skill_name, display_name, description, agent_type, "
                  "skill_path, scope, owner_id, created_by, updated_by) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (skill_name, skill_name, description, agent_type, skill_name, scope,
                   owner_id, created_by, created_by))
        return int(c.rowcount or 0)


def delete_skill_row(skill_name: str, scope: str, owner_id: str) -> int:
    """按 (skill_name, scope, owner_id) 删除技能行。"""
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM skill WHERE skill_name=%s AND scope=%s AND owner_id=%s",
                  (skill_name, scope, owner_id))
        return int(c.rowcount or 0)


def delete_skill_by_id(skill_id: int) -> int:
    """按主键删除技能行。"""
    with db_registry.cursor("runtime") as c:
        c.execute("DELETE FROM skill WHERE id=%s", (int(skill_id),))
        return int(c.rowcount or 0)


def adjust_skill_like_count(skill_id: int, delta: int) -> int:
    """点赞计数增减（delta 正负决定 +1/-1，原子自增避免读改写丢更新）。"""
    op = "+" if int(delta) >= 0 else "-"
    with db_registry.cursor("runtime") as c:
        c.execute(f"UPDATE skill SET like_count=like_count{op}1 WHERE id=%s", (int(skill_id),))
        return int(c.rowcount or 0)


# ---------- 凭据写原语（P3-5f-3：mgmt 进程写 runtime 基表） ----------

def insert_runtime_credential(token_hash: str, name: str, scope: str, owner_id: str,
                              owner_name: str, repo_key: str, org_id: str,
                              cred_type: str = "worker", platform: str = "",
                              credential_uid: str = "",
                              max_concurrent: int = 0) -> dict[str, Any]:
    """新建 runtime 凭据。名称全局唯一：撞唯一约束时返回 duplicate（**不抛异常**），
    调用方据此回 400 —— 若这里抛异常，意图会被当成可重试失败而无限重放。

    org_id 归一（D105 第三批后 TEXT 列）：org_id 列已 TEXT 化（''=未归属哨兵，
    db_setup 幂等补列 + 迁移 2026111700xx 同形）。「个人设备/未归属组织」空串直存
    ''；uuid/组织 id 字符串原样存。**不再 int() 强转**——旧 int 列时代空串写 int 会
    1366 才做的 0 归一，在 TEXT 列上会产出 '0' 脏值：可见性过滤按新口径
    （org_id in ('', <org uuid>)）比对时 '0' 永不匹配 → 个人组织下 global 凭据
    全部不可见（s3/s4 生成后页面消失的实测根因）。历史 '0' 行由调用方可见性
    过滤按哨兵兼容（见 settings 列表端点），本函数不再制造新脏值。
    """
    _org_val = str(org_id).strip() if str(org_id if org_id is not None else "").strip() not in ("", "None") else ""
    with _any_cursor(write=True) as c:
        try:
            _rc_cols = ["token_hash", "name", "scope", "owner_id", "owner_name", "repo_key", "org_id"]
            _rc_vals = [token_hash, name, scope, owner_id, owner_name, repo_key, _org_val]
            # [沙箱迁移 i7] cred_type/platform 列； credential_uid 稳定键——旧库缺列由迁移兜底
            for _col, _val in (("status", "active"),
                               ("cred_type", cred_type or "worker"), ("platform", platform or ""),
                               ("credential_uid", credential_uid or "")):
                _rc_cols.append(_col)
                _rc_vals.append(_val)
            # worker 总并发上限；仅显式配置（>0）才写，缺列老库不受影响。
            try:
                _mc_val = int(max_concurrent or 0)
            except (TypeError, ValueError):
                _mc_val = 0
            if _mc_val > 0:
                _rc_cols.append("max_concurrent")
                _rc_vals.append(_mc_val)
            c.execute(f"INSERT INTO runtime_credentials ({', '.join(_rc_cols)}) "
                      f"VALUES ({','.join('?' * len(_rc_cols))})",
                      tuple(_rc_vals))
            return {"action": "inserted", "id": int(c.lastrowid or 0)}
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if "UNIQUE" in msg or "1062" in msg or "Duplicate" in msg:
                return {"action": "duplicate", "id": 0}
            raise


def credential_usage_log_insert_many(rows: list) -> None:
    """批量写入凭据使用审计行（参数化，空列表直接返回）。

    归属：表属 runtime 域，写语句由本域持有；kernel 的异步 flush 只负责攒批与调用本函数。
    连接语义：`_any_cursor(write=True)` 走 db_registry 的**线程本地**连接（三库自有 DSN 为
    autocommit，单库/测试回落进程库），因此后台线程与主线程事务互不干扰 —— 与原先 kernel
    侧「后台线程独立连接」的诉求一致，不再需要按 backend 手写 sqlite3 分支。

    rows 列序固定为：(id, credential_id, credential_kind, user_id, repo_key,
                       initiating_actor_id, executor_context, operation, created_at)
    """
    if not rows:
        return
    with _any_cursor(write=True) as c:
        c.executemany(
            "INSERT INTO grape_t_credential_usage_log (id, credential_id, credential_kind, "
            "user_id, repo_key, initiating_actor_id, executor_context, operation, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)", rows)


def credential_usage_log_prune(cutoff: str, batch: int = 500) -> int:
    """删除 created_at < cutoff 的凭据使用审计行，返回删除行数。

    两步查删（SELECT id LIMIT → DELETE IN 具体列表）：MySQL 禁止 IN 子查询带 LIMIT（1235），
    SQLite 也不支持同形态，两步法双方言安全。

    归属：grape_t_credential_usage_log 属 runtime 域，SQL 必须由本域持有。
    调用方（kernel 的保留期清理）此前直接对着该表发 SQL，是最后一处真实跨域基表直查；
    这里提供具名原语后，调用方只依赖本函数签名。
    """
    total = 0
    with _any_cursor(write=True) as c:
        while True:
            c.execute(
                "SELECT id FROM grape_t_credential_usage_log WHERE created_at < ? LIMIT ?",
                (cutoff, batch))
            ids = [r[0] for r in (c.fetchall() or [])]
            if not ids:
                break
            placeholders = ",".join("?" for _ in ids)
            c.execute(
                f"DELETE FROM grape_t_credential_usage_log WHERE id IN ({placeholders})",
                ids)
            n = int(getattr(c, "rowcount", 0) or 0)
            total += n
            if n < batch:
                break
    return total


def rename_runtime_credential(cid: str, name: str) -> int:
    """改名（仅 active 行），返回受影响行数。"""
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET name=? WHERE id=? AND status='active'",
                  (name, str(cid)))
        return int(c.rowcount or 0)


def set_runtime_credential_max_concurrent(cid: str, max_concurrent: int) -> int:
    """设置 worker（凭据）总并发上限（Issue #6734，仅 active 行），返回受影响行数。

    ``0`` = 不限额；``>=1`` = 同凭据下全部引擎 active 合计上限。
    """
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET max_concurrent=? "
                  "WHERE id=? AND status='active'", (int(max_concurrent), str(cid)))
        return int(c.rowcount or 0)


def set_runtime_credential_scope(cid: str, scope: str, repo_key: str, owner_id: str,
                                 org_id: str) -> int:
    """一次性同步 scope / repo_key / owner_id / org_id。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE runtime_credentials SET scope=%s, repo_key=%s, owner_id=%s, org_id=%s "
                  "WHERE id=%s", (scope, repo_key, owner_id, org_id, str(cid)))
        return int(c.rowcount or 0)


def delete_runtime_credential(cid: str) -> int:
    """删除凭据行 + 清理其多仓绑定行（Issue #5237，避免孤儿绑定）。"""
    with _any_cursor(write=True) as c:
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (str(cid),))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (str(cid),))
        return int(c.rowcount or 0)


def credential_health_rows_any() -> list[tuple]:
    """全部未吊销凭据的 (name, status, last_seen_at)（任意拓扑）。

    原语句在 mgmt 进程库里直查 runtime 表：三库拓扑下该库没有 runtime_credentials
    （视图 0 → 1146，被调用方 except 吞成「全部 offline」），DevStage 环境列表恒显示
    未上线。口径与原实现一致：只排除 `status='revoked'`，**不**过滤 `is_active`/空名，
    空 name 行交调用方跳过（原循环里的 `if not cname: continue`）。
    """
    return [tuple(r) for r in read_all_any("credential_health_rows")]


def credential_id_by_name_any(name: str) -> str | None:
    """按凭据名取 id（任意拓扑）。名称语义上唯一，与原实现一样只取第一行。

    不做 strip/normalize：原语句就是 `WHERE name=?` 逐字匹配；空名直接返回 None
    （避免把 `name=''` 的脏行当成命中而误删）。
    """
    _name = name or ""
    if not _name:
        return None
    row = read_one_any("credential_id_by_name", (_name,))
    return str(row[0]) if row else None


def credential_id_by_uid_any(credential_uid: str) -> int | None:
    """按凭据 uid 反查 DB 内部 id（任意拓扑/可移植方言）。

    uid 是唯一跨边界标识；mgmt 安装池建 host 行时需要 ``runtime_credentials.id``
    作本地外键（id 只落本行，不出库），反查收敛到本域具名查询。uid 为空返回 None。
    """
    _uid = (credential_uid or "").strip()
    if not _uid:
        return None
    row = read_one_any("runtime_credential_id_by_uid", (_uid,))
    return int(row[0]) if row else None


def active_sandbox_credential_ids(owner_name: str, platform: str) -> list[int]:
    """owner 名下全部 active 沙箱平台凭据 id（任意拓扑/可移植方言）。

    [DevBox 409 闸门 12-02] runtime_credentials 归 runtime 域——mgmt 进程的
    devbox 路由必须经本面读，直连本进程主库（mgmt 库）会查到空影表，
    上限闸形同虚设（实测连发多枚，relay Key 配额泄漏）。
    闸门只限"自动换发"凭据：是否自动由 mgmt 侧 Provider relay 档案判定，
    故取全量 id 而非 LIMIT 1。
    """
    _o = (owner_name or "").strip()
    if not _o or not platform:
        return []
    rows = read_all_any("active_sandbox_credentials_by_owner", (_o, platform))
    return [int(r[0]) for r in (rows or [])]


def active_sandbox_credentials_personal(owner_name: str, platform: str) -> list[int]:
    """owner 名下 active 的 personal 沙箱凭据 id（按 scope 直查索引，不扫多行）。

    ``scope IN ('user','')``：空串是 legacy 旧数据，按 personal 兜底识别（旧数据回填
    前不静默漏掉）。同 owner 多行按 id 倒序，调用方取最新一条 → 结果确定。
    """
    _o = (owner_name or "").strip()
    if not _o or not platform:
        return []
    rows = read_all_any("active_sandbox_credentials_personal", (_o, platform))
    return [int(r[0]) for r in (rows or [])]


def active_sandbox_credentials_repo(owner_name: str, platform: str) -> list[int]:
    """owner 名下 active 的 repo 级沙箱凭据 id（``scope='repo'``，id 倒序取最新）。"""
    _o = (owner_name or "").strip()
    if not _o or not platform:
        return []
    rows = read_all_any("active_sandbox_credentials_repo", (_o, platform))
    return [int(r[0]) for r in (rows or [])]


def runtime_credential_owner_name(credential_id) -> str:
    """按凭据 id 取 owner_name（吊销回收链反查 owner 用；查不到回 ''）。"""
    try:
        row = read_one_any("runtime_credential_owner_by_id", (credential_id,))
    except Exception:
        return ""
    return str(row[0]) if row else ""


def purge_env_credential_any(env_name: str) -> dict[str, Any]:
    """按凭据名清理 DevStage 环境的 runtime 半区（任意拓扑 + 域内事务）。

    与 `purge_runtime_credential` 同一口径：摘绑会话 → 删能力 → 删引擎行 → 删凭据行；
    入口从凭据 id 换成凭据名（mgmt 侧只持有 env.name，创建环境时 name = env.name）。
    返回 {found, cid, rids, sessions, caps, engines, deleted}；`rids` 交回调用方清
    mgmt 侧 `devops_agent_runtime_binding`（跨域边界不把 mgmt 表名传进来）。
    凭据不存在时 found=False 且**不做任何写**（原实现同样只在命中后才动手）。
    """
    out: dict[str, Any] = {"found": False, "cid": "", "rids": [], "sessions": 0,
                           "caps": 0, "engines": 0, "deleted": 0}
    cid = credential_id_by_name_any(env_name)
    if not cid:
        return out
    out["found"] = True
    out["cid"] = cid
    out.update(purge_runtime_credential(cid))
    return out


def upsert_repo_credential(repo_key: str, cred_type: str, value: str,
                           updated_at: str) -> dict[str, Any]:
    """仓库凭据幂等 upsert（表归 insight，写原语在该域 public；返回 {action, id}）。"""
    from src.domains.insight import public as _insight_cred

    return _insight_cred.upsert_repo_credential_value(repo_key, cred_type, value, updated_at)


def clear_repo_credential(repo_key: str, cred_type: str, updated_at: str) -> int:
    """清空仓库凭据值（value=''，保留行；表归 insight）。"""
    from src.domains.insight import public as _insight_cred

    return _insight_cred.clear_repo_credential_value(repo_key, updated_at, cred_type)


def ensure_device_credential(hostname: str, token_hash: str, last_ip: str) -> dict[str, Any]:
    """本机指标上报的 device 凭据行（scope='global'）幂等登记。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id FROM runtime_credentials WHERE device_name=%s AND scope='global' LIMIT 1",
                  (hostname,))
        row = c.fetchone()
        if row:
            return {"action": "exists", "id": int(row[0])}
        try:
            c.execute("INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status, last_ip) "
                      "VALUES (%s,%s,%s,'global','active',%s)",
                      (token_hash, hostname, hostname, last_ip))
            return {"action": "inserted", "id": int(c.lastrowid or 0)}
        except Exception as exc:  # noqa: BLE001
            if "UNIQUE" in str(exc) or "1062" in str(exc) or "Duplicate" in str(exc):
                return {"action": "duplicate", "id": 0}
            raise


def touch_credential_metrics(hostname: str, last_seen_at: str, last_ip: str = "",
                             cpu_percent: float = 0, memory_percent: float = 0,
                             disk_percent: float = 0, tmp_percent: float = 0,
                             bandwidth_percent: float = 0, bandwidth_mbps: float = 0,
                             load_avg: str = "") -> int:
    """刷新 device 凭据的在线指标（15s 心跳；同值重放无副作用）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE runtime_credentials SET last_seen_at=%s, last_ip=%s, cpu_percent=%s, "
                  "memory_percent=%s, disk_percent=%s, tmp_percent=%s, bandwidth_percent=%s, "
                  "bandwidth_mbps=%s, load_avg=%s WHERE device_name=%s AND scope='global'",
                  (last_seen_at, last_ip, cpu_percent, memory_percent, disk_percent, tmp_percent,
                   bandwidth_percent, bandwidth_mbps, load_avg, hostname))
        return int(c.rowcount or 0)


# ---------- 本机指标上报的任意拓扑原语（insight 进程 15s 心跳） ----------
# 上面两个 `ensure_device_credential` / `touch_credential_metrics` 直连
# `db_registry.cursor("runtime")`，只在 runtime 自有 DSN 下可用（单库拓扑抛
# RuntimeError）。insight 进程的 server_metrics 循环原来在**进程库**里直查/直写
# runtime_credentials：三库拓扑下进程库没有该表（视图 0）→ 1146 → 被外层 except
# 吞成「register failed / upload failed」，本机 device 常量从未登记、指标从未刷新。
# 下面三个走 `_any` 族（自有 DSN 优先、单库回落进程库），SQL 只留本模块一份。


def device_credential_id_any(hostname: str) -> int | None:
    """本机 device 凭据行 id（scope='global'，任意拓扑）。

    与原语句逐字一致：`WHERE device_name=? AND scope='global'`，只取第一行
    （原实现 `fetchone()`，不加 LIMIT —— 保持可逐字比对）。
    """
    row = read_one_any("runtime_credential_device_id", (hostname,))
    return int(row[0]) if row else None


def register_device_credential_any(hostname: str, token_hash: str, last_ip: str) -> dict[str, Any]:
    """幂等登记本机 device 凭据行（scope='global'，任意拓扑）。

    口径与原实现逐点一致：先按 (device_name, scope='global') 判存，命中即**不写**
    （返回 exists）；缺失才 INSERT（name=device_name、status='active'、last_ip）。
    `name` 带 UNIQUE 约束，同机换 scope 的存量行会让 INSERT 撞键——原实现由外层
    except 吞成「register failed」，这里收敛成 duplicate 值返回；其余异常照旧上抛
    （不静默降级）。SELECT+INSERT 同一 `_any_tx()`：自有 DSN 真事务。
    """
    with _any_tx() as c:
        c.execute(_any_sql("runtime_credential_device_id"), (hostname,))
        row = c.fetchone()
        if row:
            return {"action": "exists", "id": int(row[0])}
        try:
            c.execute(_any_sql("runtime_credential_register_device"),
                      (token_hash, hostname, hostname, last_ip))
        except Exception as exc:  # noqa: BLE001 - 撞键是正常值，其它必须上抛
            _s = str(exc).upper()
            if "UNIQUE" in _s or "1062" in _s or "DUPLICATE" in _s:
                log.debug(f"register_device_credential_any duplicate: {hostname}")
                return {"action": "duplicate", "id": 0}
            raise
        return {"action": "inserted", "id": int(getattr(c, "lastrowid", 0) or 0)}


def touch_device_credential_any(hostname: str, last_seen_at: str, last_ip: str = "",
                                cpu_percent: float = 0, memory_percent: float = 0,
                                disk_percent: float = 0, tmp_percent: float = 0,
                                bandwidth_percent: float = 0, bandwidth_mbps: float = 0,
                                load_avg: str = "") -> int:
    """刷新 device 凭据在线指标（scope='global'，任意拓扑；同值重放无副作用）。

    参数顺序 = 原 UPDATE 的占位符顺序（列序逐字一致，调用方按位置传）。
    返回受影响行数：**从游标读 `rowcount`**，不取 `exec_any` 的返回值——pymysql 的
    `execute()` 返回 int（不是游标），`exec_any` 的 `getattr(cur,'rowcount',0)` 在自有
    DSN 下恒为 0（该缺陷属 `exec_any` 本体，三域同名原语均存在，本轮不扩大语义面）。
    """
    with _any_cursor(write=True) as c:
        c.execute(_any_sql("runtime_credential_touch_device"),
                  (last_seen_at, last_ip, cpu_percent, memory_percent, disk_percent,
                   tmp_percent, bandwidth_percent, bandwidth_mbps, load_avg, hostname))
        return int(getattr(c, "rowcount", 0) or 0)


# ---------- 引擎行写原语（P3-5f-2：mgmt 进程写 runtime 基表 agent_runtimes） ----------

def _sync_local_derived_tags(c, rid: int, name: str, scope: str,
                             engine_uid: str = "") -> None:
    """Issue #1208：本机直连引擎（credential_id=0）补派生 engine:/scope:/scene: 标签。

    本机直连引擎既不走 worker 注册链（runtime.py 注册分支），也没有 worker 心跳——
    心跳链的派生刷新按 `r.credential_id=?` 过滤，credential_id=0 的行永远匹配不到，
    于是这些行只带平铺 'all' 行、没有任何冒号派生行。selector 按 engine:<name> 圈池时
    它们恒判「标签不匹配」（reason=selector），命中预览里本机引擎永远进不了命中组。

    本机探测快照 upsert 是这些行唯一的写入口，所以在 UPDATE/INSERT 两处都补这一步；
    sync_derived_agent_tags 自带写放大防护与幂等替换，失败只告警，不阻断探测快照落库。
    """
    try:
        import json as _json

        from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
        c.execute("SELECT scene_tags, runtime_info FROM agent_runtimes WHERE id=?", (rid,))
        row = c.fetchone()
        scene_tags = row[0] if row else ""
        engine_type = ""
        try:
            engine_type = (_json.loads((row[1] if row and len(row) > 1 else "") or "{}")
                           .get("engine_type") or "")
        except Exception:  # noqa: BLE001 - runtime_info 脏数据按无 engine_type 处理
            engine_type = ""
        sync_derived_agent_tags(c, rid, name, scope, scene_tags,
                                engine_uid=engine_uid or "", engine_type=engine_type)
    except Exception as e:  # noqa: BLE001 - 派生失败不阻断本机探测快照
        log.warning(f"upsert_local_runtimes: agent_tags derive failed for runtime {rid}: {e}")


def _local_probe_trip_threshold() -> int:
    """本机探活软失败降级阈值（连续 N 次，Issue #4219）。

    默认 2，与远端心跳 `probe_fail_count+1>=2 → healthy=0` 同尺；env
    `RUNTIME_PROBE_FAIL_TRIP` 可调（≤0/非数字回落 2）。

    依据（B2 五源）：一次最小模型调用抖动就会误判不可用（2026-11-24 现场），故取 2
    而非 1；登记在 `.env.example` 与 `help/usage/server-environment-variables.md`。
    误降级率/恢复时长未实测 → <undecided: 探活抖动误判率实测>。
    """
    import os as _os
    try:
        _n = int(float(_os.environ.get("RUNTIME_PROBE_FAIL_TRIP", "2") or "2"))
    except Exception:
        return 2
    return _n if _n >= 1 else 2


def _read_local_probe_state(c, rid: int):
    """读本机直连行的探活累计状态 (probe_fail_count, healthy, probe_last_ok_at)。

    老库/测试独立 schema 缺 `probe_fail_count` 或 `probe_last_ok_at` 列时返回 None，
    调用方回落改动前的写法（不因缺列让本机引擎整批不落库）。
    """
    try:
        _cur = c.execute(
            "SELECT COALESCE(probe_fail_count,0), COALESCE(healthy,0), "
            "COALESCE(probe_last_ok_at,'') FROM agent_runtimes WHERE id=?",
            (rid,))
        row = _cur.fetchone() if _cur is not None else c.fetchone()
    except Exception:
        return None
    if not row:
        return None
    return int(row[0] or 0), int(row[1] or 0), (row[2] or "")


def _local_probe_verdict(prev: tuple, agent: dict, trip: int) -> dict:
    """按「失败分级 + 连续次数阈值」算出本次要落的探活字段（Issue #4219）。

    现场口径：单次软失败（ACP 握手/模型超时/预算超时/未分类异常）不得把 healthy
    覆写为 0——前 trip-1 次只把 probe_status 标成 `degraded`（可认领但降权），
    第 trip 次或任一硬失败（未安装/版本失败/spawn/模型不存在）才 healthy=0。
    """
    prev_fail, prev_healthy, prev_last_ok = prev
    ok = bool(agent.get("healthy"))
    hard = bool(agent.get("hard"))
    fail_class = str(agent.get("probe_fail_class") or "").strip().lower()
    if not ok and not fail_class:
        # 老调用方（不带分级）的失败按硬失败处理：保持改动前的保守语义
        hard = True
    if ok:
        return {"healthy": 1, "probe_status": "ok", "probe_fail_count": 0,
                "probe_last_ok_at": None}
    fail_count = prev_fail + 1
    # 不变量：最终 healthy=0 时 probe_status 必须是 failed（degraded 只允许承载
    # healthy=1 的「可认领但降权」语义）。历史 unhealthy 行或自定义 trip>2 时，
    # 软失败未达阈值也不能落成 degraded+healthy=0 的矛盾组合。
    if hard or fail_count >= trip or prev_healthy == 0:
        return {"healthy": 0, "probe_status": "failed", "probe_fail_count": fail_count,
                "probe_last_ok_at": prev_last_ok}
    return {"healthy": prev_healthy, "probe_status": "degraded", "probe_fail_count": fail_count,
            "probe_last_ok_at": prev_last_ok}


def upsert_local_runtimes(agents: list[dict], scope: str, owner_id: str, host_name: str,
                          now_iso: str) -> dict[str, Any]:
    """本机直连引擎行批量 upsert：SELECT → UPDATE/INSERT → prune → dedupe，**同一事务**。

    一次调用 = 一次"本机探测即快照"，所以不能拆成多条意图（旧 payload 重放会误删新行）。
    顺带修掉两个既有缺陷：
      · 旧实现在 mgmt 事务未提交时用**另一条连接**读 engine_capabilities → 读不到刚插的行，
        `agent_tags` 被写成 `[]`；这里在同一事务内读，tags 正确。
      · health 派生改用**本次探测的新值**（installed/healthy），而不是上一次的旧值。
    """
    import json as _json

    from src.domains.runtime.engine.health import derive_local_runtime_health

    out: dict[str, Any] = {"upserted": 0, "inserted": 0, "pruned": 0, "deduped": 0, "ids": {}}
    # 开关开启（GRAPE_DISABLE_LOCAL_ENGINE / disable_recognize_local_engine）
    # → 本机引擎落库入口整体短路：不新建、不刷新、不 prune、不 dedupe credential_id=0 行。
    # 历史行原样保留（不改 status/healthy、不删行），删除开关后下一轮探测即恢复刷新，
    # 因此回退无脏数据、无重复行。
    from src.domains.runtime.engine.engine_select import local_engine_recognition_enabled
    if not local_engine_recognition_enabled():
        out["skipped"] = True
        out["reason"] = "disable_recognize_local_engine"
        log.info("upsert_local_runtimes skipped: disable_recognize_local_engine is on "
                 "(local direct engines are not recognized)")
        return out
    names: list[str] = []
    with _any_tx() as c:
        try:
            c.execute("SET SESSION innodb_lock_wait_timeout=5")
        except Exception as _e:
            log.debug(f"src/domains/runtime/public/__init__.py best-effort skipped: {_e}")
        # engine_uid 派生轨道（UUIDv5 按自然键确定性派生，幂等防 id 漂移）；
        # 旧库缺列时整段 uid 逻辑降级跳过（与 legacy 双读路径一致）。
        from src.kernel.engine_uid import derive_engine_uid
        # uid 种子 = name 的 canonical 形，与注册写侧/重派生迁移同一输入。
        from src.domains.runtime.engine.instances import engine_uid_seed_name
        _uid_ready = False
        try:
            c.execute("SELECT engine_uid FROM agent_runtimes LIMIT 1")
            _uid_ready = True
        except Exception:
            _uid_ready = False
        for a in agents or []:
            name = (a.get("name") or "").strip().lower()
            if not name:
                continue
            names.append(name)
            _engine_uid = derive_engine_uid("", engine_uid_seed_name(name), scope, owner_id, host_name)
            _ls = _json.dumps(a.get("local_skills") or [], ensure_ascii=False)
            _detail = a.get("local_skills_detail")
            _detail_json = _json.dumps(_detail, ensure_ascii=False) if _detail is not None else ""
            row = None
            if _uid_ready:
                # uid 优先匹配（稳定键，幂等防漂移）；未迁移库回退 legacy 路径
                c.execute("SELECT id FROM agent_runtimes WHERE engine_uid=? LIMIT 1",
                          (_engine_uid,))
                row = c.fetchone()
            if not row:
                c.execute(
                    "SELECT id FROM agent_runtimes WHERE name=? AND scope=? AND owner_id=? "
                    "AND credential_id=0 AND (host_name=? OR host_name='' OR host_name IS NULL) "
                    "ORDER BY CASE WHEN host_name=? THEN 0 ELSE 1 END, id LIMIT 1",
                    (name, scope, owner_id, host_name, host_name))
                row = c.fetchone()
            if row:
                rid = int(row[0])
                # 本机探活改为「失败分级 + 连续次数阈值」——单次软失败不再
                # 直接把 healthy 覆写为 0（现场：一次模型调用抖动 → 认领闸门拒 10 分钟
                # → 同一 WARNING 刷 2,353 条）。老库缺 probe_fail_count/probe_last_ok_at
                # 列时 _read_local_probe_state 返回 None，整体回落改动前的写法。
                _prev_state = _read_local_probe_state(c, rid)
                _verdict = (_local_probe_verdict(_prev_state, a, _local_probe_trip_threshold())
                            if _prev_state is not None else None)
                _healthy_store = (_verdict["healthy"] if _verdict else (1 if a.get("healthy") else 0))
                _status_store = (_verdict["probe_status"] if _verdict
                                 else (a.get("probe_status") or ("ok" if a.get("healthy") else "failed")))
                _error_store = a.get("probe_error", "")
                if not _error_store and a.get("probe_fail_class"):
                    # 软失败没有模型/CLI 错误文案时，把分级原因带进 probe_error 供运行时页取证
                    _error_store = f"probe_fail_class={a.get('probe_fail_class')}"
                _derived = derive_local_runtime_health(bool(a.get("installed")), bool(_healthy_store))
                try:
                    c.execute("UPDATE agent_runtimes SET status='online', last_seen_at=?, health=? "
                              "WHERE id=?", (now_iso, _derived, rid))
                except Exception:  # noqa: BLE001 - 无遗留 health 列的库
                    c.execute("UPDATE agent_runtimes SET status='online', last_seen_at=? WHERE id=?",
                              (now_iso, rid))
                # probe_* 必须一起写回：本地探测是直连引擎唯一的健康来源，
                # 缺了它 probe_status 永远 pending → claim 侧把"未探测"当低分 → 拒绝认领
                # （2026-11-15 实证：本机 4 个直连引擎全部 pending，任务无人认领或认领后不执行）。
                c.execute(
                    "UPDATE agent_runtimes SET display_name=?, installed=?, cli_path=?, version=?, "
                    "healthy=?, pip_package=?, updated_at=?, local_skills=?, "
                    "skill_scan_result=?, host_name=?, "
                    "probe_status=?, probe_latency=?, probe_error=?, probe_last=?, "
                    "probe_ok_streak=CASE WHEN ? THEN COALESCE(probe_ok_streak,0)+1 ELSE 0 END "
                    "WHERE id=?",
                    (a.get("display_name", name), 1 if a.get("installed") else 0,
                     a.get("cli_path", ""), a.get("version", ""),
                     _healthy_store, a.get("pip_package", ""), now_iso,
                     _ls, _detail_json, host_name,
                     _status_store,
                     int(a.get("probe_latency") or 0),
                     _error_store, now_iso,
                     1 if a.get("healthy") else 0,
                     rid))
                if _verdict is not None:
                    # 阈值计数与「最近一次通过」证据列（独立语句 + 缺列静默，
                    # 不把上面那条主 UPDATE 一起拖进异常路径）。
                    try:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_fail_count=?, probe_last_ok_at=? "
                            "WHERE id=?",
                            (_verdict["probe_fail_count"],
                             now_iso if _verdict["probe_last_ok_at"] is None
                             else _verdict["probe_last_ok_at"],
                             rid))
                    except Exception as _eplo:
                        log.debug(f"upsert_local_runtimes probe threshold columns skipped: {_eplo}")
                if _uid_ready:
                    # uid 派生轨道写回（UPDATE 路径）
                    # 种子取 canonical name 后，别名行本轮的派生值会与
                    # 存量 uid 不同 → 先按映射改绑引用轨道再覆盖，避免孤儿引用。
                    _prev = c.execute("SELECT engine_uid FROM agent_runtimes WHERE id=?",
                                      (rid,)).fetchone()
                    _prev_uid = (_prev[0] or "") if _prev else ""
                    if _prev_uid and _prev_uid != _engine_uid:
                        rebase_engine_uid_references(c, _prev_uid, _engine_uid)
                    c.execute("UPDATE agent_runtimes SET engine_uid=? WHERE id=?",
                              (_engine_uid, rid))
                # 后续：本机发现的 UPDATE 分支原先不补角色行 —— 引擎一旦
                # 只剩派生行就再也回不来（A7 fail-closed）。这里按「角色行为空才补」补齐。
                try:
                    from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc_u
                    _ensure_rc_u(c, rid, now_iso=now_iso)
                except Exception as _ercu:
                    log.warning(f"upsert_local_runtimes role caps ensure (update) failed (runtime={rid}): {_ercu}")
                # 本机直连引擎补三维度派生标签（否则 selector 圈池恒不命中）
                _sync_local_derived_tags(c, rid, name, scope, _engine_uid)
                out["upserted"] += 1
                out["ids"][name] = rid
                continue
            if not a.get("installed"):
                continue
            # （review Required）：新引擎首写与 UPDATE 分支同口径——
            # 把「刚发现的新行」视作健康起点 prev=(0,1,"") 走失败分级/阈值判定，避免
            # 首次发现即软失败被直写成 healthy=0（认领闸门与池可达性随即拒掉整轮）。
            _ins_verdict = _local_probe_verdict((0, 1, ""), a, _local_probe_trip_threshold())
            if _uid_ready:
                c.execute(
                    "INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
                    "pip_package, scope, owner_id, local_skills, skill_scan_result, host_name, "
                    "last_seen_at, updated_at, probe_status, probe_latency, probe_last, probe_ok_streak, engine_uid) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (name, a.get("display_name", name), 1, a.get("cli_path", ""), a.get("version", ""),
                     _ins_verdict["healthy"], a.get("pip_package", ""), scope, owner_id,
                     _ls, _detail_json, host_name, now_iso, now_iso,
                     _ins_verdict["probe_status"],
                     int(a.get("probe_latency") or 0), now_iso,
                     1 if a.get("healthy") else 0, _engine_uid))
            else:
                c.execute(
                "INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
                "pip_package, scope, owner_id, local_skills, skill_scan_result, host_name, "
                "last_seen_at, updated_at, probe_status, probe_latency, probe_last, probe_ok_streak) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, a.get("display_name", name), 1, a.get("cli_path", ""), a.get("version", ""),
                 _ins_verdict["healthy"], a.get("pip_package", ""), scope, owner_id,
                 _ls, _detail_json, host_name, now_iso, now_iso,
                 # 新引擎首写就带上探测结果，避免"插入即 pending"再走一轮认领被拒
                 _ins_verdict["probe_status"],
                 int(a.get("probe_latency") or 0), now_iso,
                 1 if a.get("healthy") else 0))
            rid = int(c.lastrowid or 0)
            # 新行首写补阈值列（通过 → 计数清零并写最近通过时间；失败 →
            # 计数=1 并保留空的最近通过时间），与 UPDATE 分支同口径；老库缺列静默跳过。
            try:
                c.execute(
                    "UPDATE agent_runtimes SET probe_fail_count=?, probe_last_ok_at=? WHERE id=?",
                    (_ins_verdict["probe_fail_count"],
                     now_iso if _ins_verdict["probe_last_ok_at"] is None
                     else _ins_verdict["probe_last_ok_at"], rid))
            except Exception as _eins:
                log.debug(f"upsert_local_runtimes insert probe threshold columns skipped: {_eins}")
            # A8 兼容：本机发现若带角色声明（role_tags），按声明播种；
            # 无声明维持存量口径补 'all'（任意角色可认领）。
            _seed_roles_l: list = []
            try:
                _dr = a.get("role_tags")
                if isinstance(_dr, list):
                    _seed_roles_l = [str(t).strip().lower() for t in _dr if str(t).strip()]
            except Exception:
                _seed_roles_l = []
            try:
                from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as _KAR_L
                _seed_roles_l = [t for t in dict.fromkeys(_seed_roles_l) if t in _KAR_L]
            except Exception:
                _seed_roles_l = []
            # 后续：只按「角色行是否为空」判定（派生行 engine:/scene:/scope: 不算），
            # 空则按声明/all 补齐 —— 见 engine/role_caps.py（原判定用 LIMIT 1 任意行，
            # 派生行在表里就再也不会补 all，导致空角色引擎 fail-closed 且永不恢复）。
            try:
                from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc
                _ensure_rc(c, rid, declared=_seed_roles_l, user_set=0, now_iso=now_iso)
            except Exception as _erc:
                log.warning(f"upsert_local_runtimes role caps ensure failed (runtime={rid}): {_erc}")
            c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 ORDER BY tag",
                      (rid,))
            tags = [r[0] for r in c.fetchall()]
            c.execute("UPDATE agent_runtimes SET agent_tags=? WHERE id=?",
                      (_json.dumps(tags, ensure_ascii=False), rid))
            # 新建的本机直连引擎同样补三维度派生标签（与 UPDATE 路径同口径）
            _sync_local_derived_tags(c, rid, name, scope, _engine_uid)
            out["inserted"] += 1
            out["ids"][name] = rid

        if names:
            ph = ",".join(["?"] * len(names))
            # 过期行删除走显式清理链（池/能力/会话/绑定/场景 + 对账报告），
            # MySQL RESTRICT FK 兜底防漏（不静默级联蒸发）——与供体 save_agent_runtimes 口径一致。
            # 必须在 DELETE 之前执行（行删掉后 stale 集合查不到了）。
            try:
                _stale_ids = [r[0] for r in c.execute(
                    f"SELECT id FROM agent_runtimes WHERE scope=? AND owner_id=? AND credential_id=0 "
                    f"AND host_name=? AND lower(name) NOT IN ({ph})",
                    (scope, owner_id, host_name, *names)).fetchall()]
                if _stale_ids:
                    # 事务内调用：改绑写不自行提交，与后续 prune DELETE 同属一个事务
                    reconcile_for_caller(c, _stale_ids, 0, reason="refresh stale engines",
                                         commit=False)
            except Exception as _se:
                log.warning(f"upsert_local_runtimes stale-cleanup rebind skipped: {_se}")
            c.execute(f"DELETE FROM agent_runtimes WHERE scope=? AND owner_id=? AND credential_id=0 "
                      f"AND host_name=? AND lower(name) NOT IN ({ph})",
                      (scope, owner_id, host_name, *names))
            out["pruned"] = int(c.rowcount or 0)
        # DELETE 前先把待删行的跨表引用改绑到保留行（孤儿引用/静默失效防护）
        try:
            _dup_rows = c.execute(
                "SELECT id, lower(name), scope, owner_id, COALESCE(org_id, 0), COALESCE(host_name, '') "
                "FROM agent_runtimes WHERE credential_id=0 AND id NOT IN "
                "(SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 "
                "GROUP BY lower(name), scope, owner_id, COALESCE(org_id, 0), COALESCE(host_name, ''))"
            ).fetchall()
            for _dup_id, _n, _sc, _ow, _org, _host in _dup_rows:
                _keep = c.execute(
                    "SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 AND lower(name)=? "
                    "AND scope=? AND owner_id=? AND COALESCE(org_id, 0)=? AND COALESCE(host_name, '')=?",
                    (_n, _sc, _ow, _org, _host)).fetchone()
                if _keep and _keep[0] and _keep[0] != _dup_id:
                    # 事务内调用：改绑写不自行提交，与紧随其后的去重 DELETE 同一事务
                    reconcile_for_caller(c, [_dup_id], _keep[0], commit=False)
        except Exception as _re:
            log.warning(f"upsert_local_runtimes rebind-before-dedup skipped: {_re}")
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=0 AND id NOT IN "
                  "(SELECT MIN(id) FROM agent_runtimes WHERE credential_id=0 "
                  "GROUP BY lower(name), scope, owner_id, COALESCE(org_id,0), COALESCE(host_name,''))")
        out["deduped"] = int(c.rowcount or 0)
    return out


def ensure_default_runtime(name: str, display_name: str, installed: int, cli_path: str,
                           version: str, healthy: int, pip_package: str,
                           scope: str) -> dict[str, Any]:
    """确保存在默认引擎行（本机直连 credential_id=0），返回 {id, created}。

    Issue #5294：开关开启（``disable_recognize_local_engine``）时不识别本机引擎——
    既不复用也不新建 ``credential_id=0`` 占位行，返回 ``{"id": 0, "created": False,
    "disabled": True}``；调用方（mgmt 兼容层）据此返回 None，与「无可用引擎」同语义。
    """
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return {"id": 0, "created": False, "disabled": True}
    with _any_tx() as c:
        c.execute("SELECT ar.id FROM agent_runtimes ar "
                  "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                  "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id='' "
                  "AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') "
                  "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC "
                  "LIMIT 1", (name, scope))
        row = c.fetchone()
        if row:
            return {"id": int(row[0]), "created": False}
        c.execute("INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
                  "pip_package, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,'')",
                  (name, display_name, int(installed), cli_path, version, int(healthy), pip_package, scope))
        return {"id": int(c.lastrowid or 0), "created": True}


def set_agent_tags(runtime_id: int, tags: list[str]) -> int:
    """回写 agent_runtimes.agent_tags（engine_capabilities 的 JSON 快照）。"""
    import json as _json
    with _any_cursor(write=True) as c:
        c.execute("UPDATE agent_runtimes SET agent_tags=? WHERE id=?",
                  (_json.dumps(list(tags or []), ensure_ascii=False), int(runtime_id)))
        return int(c.rowcount or 0)


def set_desired_plugins(runtime_id: int, names: list[str]) -> int:
    """覆盖 agent_runtimes.desired_plugins（Issue #5490 期望插件声明）。

    归属 runtime 域；mgmt 等跨域调用方必须走本门面，禁止直写进程库。
    """
    import json as _json
    from datetime import datetime, timezone
    with _any_cursor(write=True) as c:
        c.execute("UPDATE agent_runtimes SET desired_plugins=?, updated_at=? WHERE id=?",
                  (_json.dumps(list(names or []), ensure_ascii=False),
                   datetime.now(timezone.utc).isoformat(), int(runtime_id)))
        return int(c.rowcount or 0)


def _desired_plugin_list(raw) -> list[str]:
    """期望插件列 → 保序去重名称列表（解码单点在 resolver.parse_plugin_names）。"""
    from src.domains.mgmt.plugins.resolver import parse_plugin_names
    return parse_plugin_names(raw)


def merge_desired_plugins(runtime_id: int, names: list[str]) -> dict:
    """CAS 合并期望插件列，保留控制台并发写入的既有声明（Issue #6913）。

    读 current → 追加缺失 → ``UPDATE ... WHERE id=? AND COALESCE(desired_plugins,'')=?``；
    控制台 PUT 在读取之后改写该列时 rowcount=0，重读重试，杜绝整列覆盖造成的丢失更新。
    返回 ``{"found", "added", "desired_plugins"}``；行不存在 ``found=False``。
    """
    import json as _json
    from datetime import datetime, timezone
    rid = int(runtime_id or 0)
    if rid <= 0:
        return {"found": False, "added": [], "desired_plugins": []}
    wanted = [str(n).strip() for n in (names or []) if str(n or "").strip()]
    current: list[str] = []
    # 每次 CAS 失败后重新开一条语句读取最新已提交值：MySQL 的 REPEATABLE READ 下
    # 同一事务内重读只会看到旧快照，必须离开原事务才能真正读到控制台并发写入。
    for _ in range(5):
        row = read_one_any("agent_runtimes_plugin_state", (rid,))
        if not row:
            return {"found": False, "added": [], "desired_plugins": []}
        raw = row[0] or ""
        current = _desired_plugin_list(raw)
        present = set(current)
        added = [n for n in wanted if n not in present]
        if not added:
            return {"found": True, "added": [], "desired_plugins": current}
        merged = current + added
        with _any_cursor(write=True) as c:
            c.execute(
                "UPDATE agent_runtimes SET desired_plugins=?, updated_at=? "
                "WHERE id=? AND COALESCE(desired_plugins,'')=?",
                (_json.dumps(merged, ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat(), rid, raw))
            updated = int(getattr(c, "rowcount", 0) or 0)
        if updated == 1:
            return {"found": True, "added": added, "desired_plugins": merged}
    return {"found": True, "added": [], "desired_plugins": current,
            "error": "cas_conflict"}


def purge_runtime_credential(cid: str, detach_sessions: bool = True,
                            drop_capabilities: bool = True) -> dict[str, Any]:
    """吊销凭据：删凭据行 + 级联其引擎行（可选摘绑会话 / 删能力），**一个事务**。

    返回 {rids, sessions, chat_sessions, caps, engines, deleted}；mgmt 侧还要清理场景 JSON，
    所以把 rids 交回调用方（跨域边界不传 mgmt 表名）。

    Issue #4045：`chat_agent_session` 与 `devops_agent_session` 同批摘绑（`runtime_id=0`），
    **保留 `engine_uid`**——引擎行删除后 uid 虽不可解析，但保留「原绑的是哪台引擎」的可审计/
    可重绑定线索，读路径可据此重解析（`session_manager._chat_config_row_engine`）。

    默认参数下走 `RuntimeRefReconciler`（reason="revoke"）统一对账：除两张会话表外，
    还收敛池/能力/历史绑定/场景引用，避免其它删行路径留下同类悬空引用。
    """
    cid_s = str(cid)
    out: dict[str, Any] = {"rids": [], "sessions": 0, "chat_sessions": 0,
                           "caps": 0, "engines": 0, "deleted": 0}
    with _any_tx() as c:
        c.execute("SELECT id FROM agent_runtimes WHERE credential_id=?", (cid_s,))
        rids = [int(r[0]) for r in c.fetchall()]
        out["rids"] = rids
        if rids:
            ph = ",".join(["?"] * len(rids))
            if detach_sessions and drop_capabilities:
                # / ：删引擎行前统一走引用对账（会话/池/能力/绑定/场景），
                # 避免只覆盖 devops+chat 两张表而漏掉 agent_type_runtime_pool /
                # devops_agent_runtime_binding / 场景 engine_runtime_ids 等引用。
                try:
                    _rep = reconcile_for_caller(c, rids, 0, reason="revoke", commit=False)
                except Exception as _re:  # noqa: BLE001 - 兜底不阻断吊销主流程
                    log.warning(f"purge_runtime_credential reconcile skipped: {_re}")
                    _rep = {}
                out["sessions"] = int((_rep or {}).get("sessions_reset", 0) or 0)
                out["chat_sessions"] = int((_rep or {}).get("chat_sessions_reset", 0) or 0)
                out["caps"] = int((_rep or {}).get("capability_rows_deleted", 0) or 0)
                if not _rep:
                    # 对账通道不可用：至少保证 chat/devops 两条主引用摘绑（保留 engine_uid）
                    c.execute(f"UPDATE devops_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["sessions"] = int(c.rowcount or 0)
                    c.execute(f"UPDATE chat_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["chat_sessions"] = int(c.rowcount or 0)
                    c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["caps"] = int(c.rowcount or 0)
            else:
                if detach_sessions:
                    c.execute(f"UPDATE devops_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["sessions"] = int(c.rowcount or 0)
                    # chat 会话配置同事务摘绑（原缺口：只摘 devops 侧 → runtime_id 悬空
                    # 持续打 `get_chat_config: runtime_id=… 不存在` 并静默回落本机直连）
                    c.execute(f"UPDATE chat_agent_session SET runtime_id=0 WHERE runtime_id IN ({ph})",
                              tuple(rids))
                    out["chat_sessions"] = int(c.rowcount or 0)
                if drop_capabilities:
                    c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({ph})", tuple(rids))
                    out["caps"] = int(c.rowcount or 0)
            c.execute(f"DELETE FROM agent_runtimes WHERE id IN ({ph})", tuple(rids))
            out["engines"] = int(c.rowcount or 0)
        # 凭据吊销同事务清理多仓绑定行（显式清理链覆盖新表）
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (cid_s,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid_s,))
        out["deleted"] = int(c.rowcount or 0)
    return out


def change_credential_scope(cid: str, scope: str, repo_key: str, owner_id: str,
                           org_id: str) -> dict[str, Any]:
    """切换凭据 scope：凭据行 + 其引擎行 + 同凭据重名引擎行合并，**一个事务**。

    合并口径与原 `merge_duplicate_engine_rows` 一致：按 (credential_id, lower(name)) 去重、
    保留 MAX(id)、迁移 capabilities 与 tags_user_set。返回 {credential, engines, merged}。
    """
    import json as _json  # noqa: F401 (保持与其它写原语同风格)

    cid_s = str(cid)
    out: dict[str, Any] = {"credential": 0, "engines": 0, "merged": {}}
    with _any_tx() as c:
        c.execute("UPDATE runtime_credentials SET scope=?, repo_key=?, owner_id=?, org_id=? "
                  "WHERE id=?", (scope, repo_key or None, owner_id, org_id, cid_s))
        out["credential"] = int(c.rowcount or 0)

        # ---- 合并同凭据下的重名引擎行（保留 MAX(id)）----
        rid_map: dict[int, int] = {}
        c.execute("SELECT id, lower(name), tags_user_set FROM agent_runtimes WHERE credential_id=?",
                  (cid_s,))
        groups: dict[str, list[tuple[int, int]]] = {}
        for rid, lname, tus in c.fetchall():
            groups.setdefault(str(lname or ""), []).append((int(rid), int(tus or 0)))
        replaced_ids: list[int] = []
        for _lname, items in groups.items():
            if len(items) < 2:
                continue
            items_sorted = sorted(items, key=lambda x: x[0])
            surviving = items_sorted[-1][0]
            replaced = [rid for rid, _ in items_sorted[:-1]]
            c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1", (surviving,))
            if not c.fetchone():
                for rid in replaced:
                    c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1", (rid,))
                    if c.fetchone():
                        c.execute("UPDATE engine_capabilities SET runtime_id=?, "
                                  "updated_at=CURRENT_TIMESTAMP WHERE runtime_id=?", (surviving, rid))
                        break
            if items_sorted[-1][1] == 0 and any(tus for _, tus in items_sorted[:-1]):
                c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (surviving,))
            for rid in replaced:
                rid_map[rid] = surviving
            replaced_ids.extend(replaced)
        if replaced_ids:
            # 删合并行前先把引用改绑到各自的保留行（本仓既有 dedupe 路径口径），
            # 否则 scope 切换会像 revoke 一样留下悬空 runtime_id。
            # 按保留行分组：同一 lower(name) 组内的 replaced 只能改绑到该组 surviving。
            _by_keep: dict[int, list[int]] = {}
            for _rid, _keep in rid_map.items():
                _by_keep.setdefault(int(_keep), []).append(int(_rid))
            for _keep, _gone in _by_keep.items():
                try:
                    # QA CS5-16：事务内调用，改绑写不自行提交（commit=False），
                    # 「凭据 scope+引用改绑」与后续 DELETE/UPDATE 保持一个事务，
                    # 提交时机统一归本函数的 `_any_tx()` 出口。
                    reconcile_for_caller(c, _gone, _keep, reason="credential-scope-merge",
                                         commit=False)
                except Exception as _re:  # noqa: BLE001 - 对账失败记 warn，不阻断 scope 切换
                    log.warning(f"change_credential_scope reconcile skipped: {_re}")
            ph = ",".join(["?"] * len(replaced_ids))
            c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({ph})", tuple(replaced_ids))
            c.execute(f"DELETE FROM agent_runtimes WHERE id IN ({ph})", tuple(replaced_ids))
        out["merged"] = {str(k): v for k, v in rid_map.items()}

        c.execute("UPDATE agent_runtimes SET scope=?, owner_id=?, org_id=?, repo_key=? "
                  "WHERE credential_id=?", (scope, owner_id, org_id, repo_key or None, cid_s))
        out["engines"] = int(c.rowcount or 0)
    # QA CS5-16：engine_rows_merged 事件移到事务提交之后发出，与注册路径
    # （engine_select.merge_duplicate_engine_rows 的 commit 后 log）口径一致，
    # 事件里的 id 映射在发出时已实际落库。
    if rid_map:
        from src.domains.runtime.engine.engine_select import log_engine_rows_merged
        log_engine_rows_merged(rid_map, cid_s, reason="credential-scope-merge")
    return out


_REASSIGN_TABLES = ("agent_runtimes", "runtime_credentials", "chat_conversations",
                    "devops_agent_session", "issue", "agent_tasks")


def reassign_repo_org_id(repo_key: str, org_id: str) -> dict[str, int]:
    """仓库迁移时把本域 4 张表的 org_id 一起改到目标组织（表名固定，不接受动态表名）。"""
    out: dict[str, int] = {}
    with db_registry.transaction("runtime") as c:
        for tbl in _REASSIGN_TABLES:
            try:
                c.execute(f"UPDATE {tbl} SET org_id=%s WHERE repo_key=%s", (org_id, repo_key))
                out[tbl] = int(c.rowcount or 0)
            except Exception as exc:  # noqa: BLE001 - 旧库缺列不致命（与原实现一致）
                out[tbl] = 0
                log_msg = f"reassign_repo_org_id({tbl}) skipped: {exc}"
                try:
                    import logging
                    logging.getLogger(__name__).warning(log_msg)
                except Exception as _e:
                    log.debug(f"src/domains/runtime/public/__init__.py best-effort skipped: {_e}")
    return out


# ---------- 命名查询白名单（P4 读路径：删视图后跨域读走 lib） ----------
# 为什么不是"任意 SQL 直通"：跨域读也要有边界。这里只登记**用到的具体查询**，
# 调用方传查询名 + 参数，未知查询名直接 KeyError —— 不给远端开任意读口子。
_READ_QUERIES: dict[str, str] = {
    "runtime_name_cred": "SELECT name, credential_id FROM agent_runtimes WHERE id=%s",
    "runtime_host_name": "SELECT host_name FROM agent_runtimes WHERE id=%s",
    "runtime_exists": "SELECT 1 FROM agent_runtimes WHERE id=%s LIMIT 1",
    "runtimes_by_credential": (
        "SELECT id, name, version, healthy, installed, status, last_seen_at, local_skills, "
        "skill_scan_result, worker_version, scene_tags, alias "
        "FROM agent_runtimes WHERE credential_id=%s"),
    "runtime_ids_by_credential": "SELECT id FROM agent_runtimes WHERE credential_id=%s",
    "runtime_ages": "SELECT id, last_seen_at, updated_at FROM agent_runtimes",
    "capability_tag_hit": (
        "SELECT 1 FROM engine_capabilities WHERE runtime_id=%s AND enabled=1 "
        "AND (tag=%s OR tag='all') LIMIT 1"),
    "engine_tags_enabled": "SELECT tag FROM engine_capabilities WHERE runtime_id=%s AND enabled=1 ORDER BY tag",
    "events_a24eb5": "SELECT seq, repo_key, issue_id, agent_type, status, runtime, result FROM events WHERE seq=%s",
    "skill_d40f5e": "SELECT id FROM skill WHERE skill_name=%s AND scope=%s AND is_active=1 LIMIT 1",
    "skill_1abf56": "SELECT display_name FROM skill WHERE skill_name=%s AND is_active=1 AND scope='official'",
    "skill_820107": "SELECT id, skill_name, scope FROM skill WHERE skill_name=%s AND is_active=1 ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END LIMIT 1",
    "skill_8d3c93": "SELECT skill_name, skill_path, scope FROM skill WHERE id=%s AND is_active=1",
    "skill_21ba32": "SELECT id, skill_name, agent_type, description, scope, owner_id, file_path, category_id FROM skill WHERE skill_name=%s AND scope='repo' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_9f2ee7": "SELECT skill_name, scope, owner_id, agent_type, category_id FROM skill WHERE id=%s AND is_active=1",
    "skill_f41425": "SELECT skill_name, owner_id, skill_path, scope FROM skill WHERE id=%s AND is_active=1",
    # skills search 覆盖 repo/user 档（MySQL 方言版，与 _ANY_QUERIES 同名键
    # 逐字同列同序）。授权由调用侧 `_skill_read_access` 逐行判定。
    "skill_scope_exact": "SELECT id, skill_name, display_name, description, agent_type, category_id, scope, owner_id, created_by FROM skill WHERE is_active=1 AND scope IN ('official','repo','user') AND (skill_name=%s OR display_name=%s) ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, skill_name",
    "skill_scope_all": "SELECT id, skill_name, display_name, description, agent_type, category_id, scope, owner_id, created_by FROM skill WHERE is_active=1 AND scope IN ('official','repo','user') ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, agent_type, skill_name",
    "skill_43d037": "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, scope, owner_id, content_hash FROM skill WHERE agent_type=%s AND is_active=1 AND scope='official' ORDER BY id",
    "skill_652318": "SELECT id FROM skill WHERE skill_name=%s AND scope='user' AND owner_id=%s",
    "skill_311fe3": "SELECT id, owner_id FROM skill WHERE skill_name=%s AND scope='user' AND is_active=1 LIMIT 1",
    "skill_94e35b": "SELECT id FROM skill WHERE skill_name=%s AND scope='official' AND is_active=1 LIMIT 1",
    "skill_015f53": "SELECT id, owner_id FROM skill WHERE skill_name=%s AND scope='repo' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_4a8bb9": "SELECT id FROM skill WHERE skill_name=%s AND scope='repo' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_17c0d2": "SELECT id FROM skill WHERE skill_name=%s AND scope='user' AND owner_id=%s AND is_active=1 LIMIT 1",
    "skill_da7be4": "SELECT id, content_hash, file_path, is_active FROM skill WHERE id=%s",
    "skill_1b908c": "SELECT id, content_hash, file_path FROM skill WHERE skill_name=%s AND scope=%s LIMIT 1",
    "skill_4b5014": "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, scope, owner_id, content_hash FROM skill WHERE id=%s AND is_active=1",
    "agent_runtimes_1c267b": "SELECT model_name FROM agent_runtimes WHERE id=%s",
    "agent_runtimes_7776a6": "SELECT COALESCE(NULLIF(r.name,''), NULLIF(r.provider,''), ''), COALESCE(rc.device_name, rc.name, '') FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id WHERE r.id=%s",
    "agent_runtimes_34b97d": "SELECT name, status, healthy FROM agent_runtimes WHERE status='online' AND healthy=1 ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END LIMIT 1",
    "agent_runtimes_a4f724": "SELECT ar.name, ar.credential_id, COALESCE(rc.device_name,''), COALESCE(rc.last_ip,''), COALESCE(ar.provider,'') FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id WHERE ar.id=%s",
    "agent_runtimes_5fd717": "SELECT status, healthy FROM agent_runtimes WHERE id=%s",
    "agent_runtimes_62d4e0": "SELECT r.credential_id, rc.scope, rc.owner_id FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=%s",
    "agent_runtimes_e6e235": "SELECT MIN(updated_at) FROM agent_runtimes",
    "agent_runtimes_808985": "SELECT ar.id FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE lower(ar.name)=%s AND ar.scope=%s AND ar.owner_id='' AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1",
    "agent_runtimes_145cfe": "SELECT ar.id FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE lower(ar.name)=%s AND ar.scope=%s AND ar.owner_id=%s AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1",
    # 开关开启（不识别本机引擎）时 `get_runtime_id_by_name` 的 lib 变体，
    # 仅把本机直连行（credential_id=0）摘出可命中集合，同名的 worker 行仍可命中。
    "agent_runtimes_145cfe_excl_local": "SELECT ar.id FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE lower(ar.name)=%s AND ar.scope=%s AND ar.owner_id=%s AND ar.credential_id<>0 AND (rc.status IS NULL OR rc.status='active') ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1",
    "agent_runtimes_b84e88": "SELECT id FROM agent_runtimes WHERE lower(name)=%s AND credential_id=0 AND installed=1 ORDER BY id LIMIT 1",
    "agent_runtimes_874081": "SELECT id FROM agent_runtimes WHERE name=%s AND scope=%s AND owner_id=%s AND credential_id=0 AND (host_name=%s OR host_name='' OR host_name IS NULL) ORDER BY CASE WHEN host_name=%s THEN 0 ELSE 1 END, id LIMIT 1",
    "runtime_credentials_619821": "SELECT rc.id, rc.device_name, rc.cpu_percent, rc.memory_percent, rc.disk_percent, rc.bandwidth_percent, COALESCE(hs.health_score, 0), rc.status, rc.last_seen_at FROM runtime_credentials rc LEFT JOIN runtime_health_scores hs ON hs.runtime_id = rc.id WHERE rc.status != 'revoked'",
    "runtime_credentials_f8ea2f": "SELECT name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_911d7f": "SELECT name, device_name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_aff203": "SELECT scope, owner_name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_7431a6": "SELECT id FROM runtime_credentials WHERE name=%s",
    "runtime_credentials_3cd287": "SELECT owner_name FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_ff9c0b": "SELECT owner_name, status FROM runtime_credentials WHERE id=%s",
    "runtime_credentials_5b448f": "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, last_ip, repo_key, org_id, spec, cred_type, platform, max_concurrent FROM runtime_credentials",
    "devops_agent_session_dcd716": "SELECT id FROM devops_agent_session WHERE repo_key=%s AND agent_type='vod'",
    "devops_agent_session_a36e5f": "SELECT runtime_id FROM devops_agent_session WHERE repo_key=%s AND agent_type=%s",
    "agent_tasks_29ab8e": "SELECT repo_key, agent_type, runtime_id, user_id, issue_id FROM agent_tasks WHERE id=%s",
    "distributed_locks_4e8732": "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=%s",
    "agent_tasks_3b1cff": "SELECT trace_id, pipeline_trace_id FROM agent_tasks WHERE id=%s",
    "agent_tasks_3e8d71": "SELECT id, repo_key, issue_id FROM agent_tasks WHERE trace_id IS NULL OR trace_id='' LIMIT %s",
    "agent_type_7eae90": "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, enable FROM agent_type ORDER BY order_num, agent_type",
    "agent_type_b07f0c": "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, enable FROM agent_type WHERE agent_type=%s",
    "autopilot_executions_018f03": "SELECT findings_json, result FROM autopilot_executions WHERE id=%s",
    "agent_tasks_b6b789": "SELECT event_seq, agent_type, skill, runtime_id, repo_key FROM agent_tasks WHERE id=%s LIMIT 1",
    "agent_tasks_6e9804": "SELECT issue_id, repo_key FROM agent_tasks WHERE id=%s LIMIT 1",
    "engine_capabilities_440c87": "SELECT id, tag, priority, enabled, created_at, updated_at FROM engine_capabilities WHERE runtime_id=%s ORDER BY tag",
    "issue_id_by_repo_number": "SELECT id FROM issue WHERE repo_key=%s AND issue_number=%s LIMIT 1",
    "repo_im_flags_latest": (
        "SELECT auto_impl_enabled, notify_enabled FROM repo_im_group_binding "
        "ORDER BY id DESC LIMIT 1"),
}


def read_one(query: str, params: tuple = ()) -> Any | None:
    """按白名单执行单行读；未知查询名抛 KeyError（不静默）。"""
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown read query: {query}")
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return c.fetchone()


def read_all(query: str, params: tuple = ()) -> list[Any]:
    """按白名单执行多行读；未知查询名抛 KeyError。"""
    sql = _READ_QUERIES.get(query)
    if sql is None:
        raise KeyError(f"unknown read query: {query}")
    with db_registry.cursor("runtime") as c:
        c.execute(sql, params)
        return list(c.fetchall() or [])


# ---------- P2 服务接口补齐（N1/N2/N3/N4/N5/N11/N12） ----------

_SKILL_LIST_COLS = ("id", "skill_name", "display_name", "description", "agent_type",
                    "scope", "owner_id", "category_id", "is_active", "is_featured",
                    "like_count", "updated_at", "org_id", "summary")


def list_skills(repo_key: str = "", q: str = "", limit: int = 50, offset: int = 0,
                active_only: bool = True) -> list[dict[str, Any]]:
    """技能列表（N1）：支持 repo_key / q / 分页；不返回 OBS 原件地址。

    `repo_key` 作用域映射：`scope='official'` 全仓可见；`scope`/`owner_id` 等于 repo_key
    的回车私有技能。上限由调用方 limit 控制（服务端 clamp 到 500）。
    """
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    sql = f"SELECT {', '.join(_SKILL_LIST_COLS)} FROM skill WHERE 1=1"
    args: list[Any] = []
    if active_only:
        sql += " AND is_active=1"
    if q:
        like = f"%{q}%"
        sql += " AND (skill_name LIKE %s OR display_name LIKE %s OR description LIKE %s)"
        args += [like, like, like]
    if repo_key:
        sql += " AND (scope='official' OR owner_id=%s OR scope=%s)"
        args += [repo_key, repo_key]
    sql += " ORDER BY is_featured DESC, id DESC LIMIT %s OFFSET %s"
    args += [limit, offset]
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        return _rows(c)


def get_skill_detail(skill_id: int, url_expires: int = 300) -> dict[str, Any] | None:
    """技能详情（N2）：字段同 N1 + `content_url`（短时效签名，无存储则空串）。"""
    row = get_skill_by_id(int(skill_id))
    if not row:
        return None
    out = {k: row.get(k) for k in _SKILL_LIST_COLS if k in row}
    out["id"] = row.get("id")
    out["summary"] = row.get("description") or ""
    out["content_url"] = ""
    key = row.get("file_path") or ""
    if key:
        try:
            from src.domains.runtime.storage import get_storage

            storage = get_storage()
            if storage is not None:
                out["content_url"] = storage.temporary_url(key, int(url_expires))
        except Exception as exc:  # noqa: BLE001 - 存储不可用不等于接口失败
            log.warning(f"skill content_url unavailable: {exc}")
    return out


def list_all_engine_capabilities(limit: int = 500, enabled_only: bool = False) -> list[dict[str, Any]]:
    """引擎×能力矩阵一次全量（N3，< 500 行）。"""
    sql = ("SELECT id, runtime_id, tag, max_concurrent, priority, enabled, updated_at "
           "FROM engine_capabilities")
    if enabled_only:
        sql += " WHERE enabled=1"
    sql += " ORDER BY runtime_id, priority DESC, tag LIMIT %s"
    with db_registry.cursor("runtime") as c:
        c.execute(sql, (max(1, min(int(limit), 500)),))
        return _rows(c)


def get_runtime_credential_meta(runtime_id: int) -> dict[str, Any] | None:
    """运行凭据元数据（N4）：**绝不返回 token_hash / 明文**。"""
    sql = ("SELECT rc.id, rc.name, rc.device_name, rc.scope, rc.owner_id, rc.owner_name, "
           "rc.repo_key, rc.status, rc.last_seen_at, rc.last_ip, rc.spec, rc.org_id, "
           "rc.cpu_percent, rc.memory_percent, rc.disk_percent, rc.load_avg "
           "FROM runtime_credentials rc WHERE rc.id=?")
    with _any_cursor() as c:
        c.execute(sql, (int(runtime_id),))
        rows = _rows(c)
    return rows[0] if rows else None


_META_NAMESPACES = ("a2a-redo", "bot_token_health", "allow_signup", "enable_aligned",
                    "admin_initialized", "global_bot_usernames", "global_bot_token_status",
                    "skill_sync", "scene_sync")


def get_meta_namespace(namespace: str, limit: int = 200) -> dict[str, str]:
    """KV 元数据批量读（N5）：仅白名单 namespace，杜绝密钥外泄。"""
    ns = (namespace or "").strip()
    if ns not in _META_NAMESPACES:
        raise ValueError(f"namespace '{ns}' 未登记（拒绝读取）")
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT `key`, `value` FROM meta WHERE `key`=%s OR `key` LIKE %s "
                  "ORDER BY `key` LIMIT %s", (ns, ns + ":%", max(1, min(int(limit), 500))))
        rows = c.fetchall()
    return {r[0]: r[1] for r in rows}


def tasks_brief_many(task_ids: list[int]) -> list[dict[str, Any]]:
    """批量取任务摘要（N11）：列表页一屏一次调用，禁止 N+1。"""
    ids = [int(t) for t in (task_ids or []) if str(t).strip().isdigit() or isinstance(t, int)]
    if not ids:
        return []
    ids = ids[:200]
    marks = ",".join(["%s"] * len(ids))
    with db_registry.cursor("runtime") as c:
        c.execute(f"SELECT id, repo_key, agent_type, skill, status, exit_code, "
                  f"runtime_id, event_seq, started_at, completed_at, created_at "
                  f"FROM agent_tasks WHERE id IN ({marks})", tuple(ids))
        rows = _rows(c)
    order = {tid: i for i, tid in enumerate(ids)}
    rows.sort(key=lambda r: order.get(int(r["id"]), 10**9) if r.get("id") is not None else 10**9)
    return rows


def task_stats_extended(repo_key: str = "", since: str | None = None) -> dict[str, Any]:
    """任务聚合统计（N12）：替代洞察侧宽 SQL（任务量/完成率/时长）。"""
    base = task_stats(repo_key, since)
    with db_registry.cursor("runtime") as c:
        sql = ("SELECT COUNT(*) AS total, "
               "SUM(CASE WHEN status IN ('completed','success') THEN 1 ELSE 0 END) AS done, "
               "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed, "
               "AVG(CASE WHEN started_at IS NOT NULL AND completed_at IS NOT NULL "
               "     THEN TIMESTAMPDIFF(SECOND, started_at, completed_at) END) AS avg_duration_s "
               "FROM agent_tasks WHERE 1=1")
        args: list[Any] = []
        if repo_key:
            sql += " AND repo_key=%s"
            args.append(repo_key)
        if since:
            sql += " AND created_at>=%s"
            args.append(since)
        c.execute(sql, tuple(args))
        row = c.fetchone()
        cols = [d[0] for d in (c.description or [])]
    return {"by_status": base, "aggregate": dict(zip(cols, row)) if row else {}}


def runtime_ids_by_engine_uids(uids: list[str]) -> list[int]:
    """engine_uid 列表 → agent_runtimes.id 列表（缺失项以 0 哨兵占位）。

    scene_precheck 的 uid-first 解析经此公开读原语取数，不再跨域调用本模块的
    私有游标；lib 模式下亦可经注册表解析。
    """
    _uids = [u for u in (uids or []) if str(u or "").strip()]
    if not _uids:
        return []
    placeholders = ",".join("?" * len(_uids))
    with _any_cursor() as c:
        c.execute(
            f"SELECT id, engine_uid FROM agent_runtimes WHERE engine_uid IN ({placeholders})",
            tuple(_uids),
        )
        rows = c.fetchall()
    found = {row[1]: row[0] for row in rows}
    return [int(found[u]) if found.get(u) else 0 for u in _uids]


def health() -> dict[str, Any]:
    try:
        with db_registry.cursor("runtime") as c:
            c.execute("SELECT COUNT(*) FROM agent_runtimes")
            n = c.fetchone()[0]
        return {"ok": True, "runtimes": n, "dsn_configured": bool(db_registry.dsn_of("runtime"))}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:160], "dsn_configured": bool(db_registry.dsn_of("runtime"))}


__all__ = ['distributed_lock', 'reconcile_pipeline_progress', 'create_task_via_issue',
           'finalize_org_issue_aggregation', 'get_issue_task_digests',
           'get_latest_task_digest', 'update_event_status', 'trigger_org_aggregate',
           'ensure_issue_card', 'update_issue_card_fields', 'ensure_agent_session', 'update_agent_session_fields', 'delete_agent_sessions', 'update_issue_agent_session_fields', "available", "list_runtimes", "list_runtimes_rows", "get_runtime",
           "task_stats", "append_task_message", "aggregate_counts", "get_skill_by_id",
           "get_skill_content_hash", "count_skills", "latest_task_for_event",
           "task_brief", "list_credential_rows", "list_repo_credentials", "has_engine_capability", "list_engine_capabilities",
           "runtime_credentials_visible_rows",
           "list_engine_tags", "query_events", "count_events", "group_events", "get_autopilot_execution", "upsert_engine_capability",
           "delete_engine_capability", "update_engine_capability", "renew_channel_lease", "acquire_channel_lease", "release_channel_lease",
           "role_caps_inventory", "role_tag_domain", "engine_cap_tag_exists", "removing_leaves_no_role", "release_all_leases", "heartbeat_instance", "list_active_instances", "health",
           "runtime_ids_by_engine_uids",
           # P3-5g 写原语（mgmt / insight 进程写 runtime 基表）
           "purge_user_rows", "delete_chat_conversations", "delete_vod_conversations",
           "detach_agent_sessions", "clear_agent_session_runtime", "ensure_agent_session",
           "stamp_task_traces", "reconcile_engine_references",
           "vod_session_id_by_repo_any", "chat_conversations_delete_by_im_channel_any",
           "vod_conversation_delete_by_session_any", "vod_agent_session_ensure_any",
           # P3-5h 写原语
           "mark_detach_rebound", "delete_autopilot_executions", "set_autopilot_findings",
           "set_repo_im_notifications", "add_event_action_filter",
           "update_event_action_filter", "delete_event_action_filter",
           # P3-5f 写原语（skill / 凭据）
           "update_skill_content", "update_skill_obs", "update_skill_category_tags", "insert_skill", "create_skill_row",
           "delete_skill_row", "delete_skill_by_id", "adjust_skill_like_count",
           "credential_id_by_uid_any",
           "insert_runtime_credential", "rename_runtime_credential",
           "set_runtime_credential_max_concurrent", "set_runtime_credential_scope",
           "delete_runtime_credential",
           "upsert_repo_credential", "clear_repo_credential",
           "ensure_device_credential", "touch_credential_metrics",
           # 本机指标上报的任意拓扑版（api/server_tasks.py insight 进程 15s 心跳）
           "device_credential_id_any", "register_device_credential_any",
           "touch_device_credential_any",
           "upsert_local_runtimes", "ensure_default_runtime", "set_agent_tags", "set_desired_plugins",
           "purge_runtime_credential", "change_credential_scope", "reassign_repo_org_id",
           # P2 服务接口补齐（N1/N2/N3/N4/N5/N11/N12）
           "list_skills", "get_skill_detail", "list_all_engine_capabilities",
           "get_runtime_credential_meta", "get_meta_namespace", "tasks_brief_many",
           "task_stats_extended",
           "read_one", "read_all",
           # P4 收口：任意拓扑可用原语（单库/sqlite 与独立 DSN 均可用；可移植方言）
           "read_one_any", "read_all_any", "exec_any", "get_meta_value_any",
           "set_meta_value_any", "set_meta_if_absent", "set_meta_values_any",
           "merge_meta_json_any", "list_featured_skills_any",
           # P4 洞察看板聚合原语（insight 只读分析域唯一取数口；任意拓扑）
           "query_events_any", "event_dashboard_metrics",
           "dashboard_task_status_counts", "dashboard_issue_status_counts",
           "dashboard_stuck_tasks", "dashboard_failed_tasks", "dashboard_task_by_source",
           "dashboard_today_status_counts", "dashboard_running_counts",
           "dashboard_avg_durations", "dashboard_workers", "dashboard_local_runtimes",
           "dashboard_runtimes_with_credential", "credential_brief", "credential_scope_owner",
           "credential_scope_owners", "cloud_sandboxes_capacity_counts",
           "cloud_sandbox_inflight_claims_by_provider",
           "task_event_map", "runtime_device_map", "agent_sessions_with_runtime",
           "efficiency_issue_contrib", "task_issue_attribution",
           "efficiency_issue_rows", "efficiency_issue_detail_rows", "efficiency_task_rows",
           "autopilot_execution_detail_any",
           "task_status_counts_by_created_any", "task_status_counts_by_completed_any",
           "task_timeout_counts_by_repo_any", "task_timing_rows_any",
           "event_cascade_counts_by_repo_any", "online_credential_count_any",
           # api server_common 运维诊断（/healthz 表探活 + /health/realtime 全量统计）
           "health_task_rows_total", "health_task_status_counts",
           "health_task_inflight_count", "health_runtime_rows",
           "task_sampler_snapshot_any",
           "issue_stage_status_rows",
           "task_issue_id_rows", "runtime_credential_display_names",
           "issue_business_stage_status_any", "issue_state_stage_any", "segment_task_rows_any",
           # A2A 派发门禁读路径（api/a2a_dispatch_guard.py；events / event_skipped 本域）
           "a2a_active_event_rows", "a2a_active_dup_rows", "a2a_window_dedup_rows",
           "a2a_previous_event_row", "a2a_storm_event_times", "a2a_storm_skip_rows",
           "runtime_credentials_gap_rows_any", "runtime_credentials_silent_rows_any",
           "agent_task_activity_rows_any", "runtime_credentials_gap_rows",
           "runtime_credentials_silent_rows", "agent_task_activity_rows",
           # 免鉴权健康端点就绪快照（insight/routes/health.py；任意拓扑）
           "agent_runtime_health_snapshot_any",
           "runtime_credential_sample_rows_any",
           "obs_overview_task_rows_any", "obs_overview_credential_status_rows_any",
           "skill_agent_type_by_priority_any", "skill_rebind_candidate_rows_any",
           # QA 结论门禁读口（src/domains/runtime/qa_gate.py；events 本域）
           "qa_gate_latest_event_any", "qa_gate_latest_pr_payload_any",
           "event_routing_payload",
           "takeover_session_status_any",
           "takeover_finish_requested_any",
           # 接管会话心跳（src/domains/mgmt/routes/takeover.py；takeover_sessions 本域）
           "takeover_touch_updated_at_any",
           "inflight_task_count_any",
           "runtime_heartbeat_alive_any",
           "cancel_issue_core", "cancel_task", "cancel_direct_task", "run_pipeline",
           "run_git", "clone_auth_scheme_for", "storage_save_bytes", "storage_delete_object","local_engine_recognition_disabled", "readonly_sandbox_audit_events", "readonly_external_api_audit_events", "AuditQueryError",]


# ---------- N13：跨域写补偿应用端点（幂等分发） ----------

def xwrite_apply(action: str, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
    """执行一条来自其它域的跨域写意图（N13）。

    约束（方案 §3.5 M1/M3/M6）：
    - action 必须在 `_XWRITE_ACTIONS` 登记（不接受调用方传 SQL/表名）；
    - `idempotency_key` 必填，目标域先登记（`cross_write.claim_applied`）再执行；
    - 未登记 action → ValueError（HTTP 400），不静默。
    """
    from src.kernel import cross_write as xw

    handlers = {
        "engine_cap_upsert": lambda p: upsert_engine_capability(
            int(p["rid"]), str(p["tag"]), priority=int(p.get("priority", 50))),
        "engine_cap_update": lambda p: update_engine_capability(
            int(p["rid"]), str(p["tag"]), int(p.get("priority", 50)), int(p.get("enabled", 1))),
        "engine_cap_delete": lambda p: delete_engine_capability(
            int(p["rid"]), p.get("tag")),
        "engine_cap_delete_all": lambda p: delete_engine_capability(int(p["rid"])),
        "task_message_append": lambda p: append_task_message(
            str(p["task_id"]), str(p.get("actor", "system")), str(p.get("content", "")),
            msg_type=str(p.get("type", "message"))),
        "agent_session_ensure": lambda p: {"created": ensure_agent_session(
            str(p["session_id"]), str(p["repo_key"]), str(p["agent_type"]),
            str(p.get("status", "idle")))},
        "agent_session_clear": lambda p: {"cleared": clear_agent_session_runtime(
            str(p["repo_key"]), str(p["agent_type"]))},
        "repo_credential_upsert": lambda p: upsert_repo_credential(
            str(p["repo_key"]), str(p["cred_type"]), str(p["value"]),
            str(p.get("updated_at", ""))),
        "repo_credential_clear": lambda p: {"cleared": clear_repo_credential(
            str(p["repo_key"]), str(p["cred_type"]), str(p.get("updated_at", "")))},
        # mgmt 删用户/合并账号时引用对账失败的重放（幂等）
        "engine_refs_reconcile": lambda p: reconcile_engine_references(
            list(p.get("runtime_ids") or []), int(p.get("keep_id") or 0),
            reason=str(p.get("reason") or "")),
    }
    fn = handlers.get(action)
    if fn is None:
        raise ValueError(f"unregistered xwrite action: {action!r}")
    if not xw.claim_applied(idempotency_key, action):
        return {"status": "duplicate", "action": action, "idempotency_key": idempotency_key}
    result = fn(payload or {})
    return {"status": "applied", "action": action, "result": result}



def upsert_event_active_guard(repo_key: str, issue_id: str, agent_type: str, seq: int,
                              created_at: str = "") -> int:
    """活动守卫状态 upsert（W2）：主键 (repo_key, issue_id, agent_type)，值取最新 seq。"""
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO event_active_guard (repo_key, issue_id, agent_type, seq, created_at) "
                  "VALUES (%s, %s, %s, %s, COALESCE(NULLIF(%s, ''), NOW())) "
                  "ON DUPLICATE KEY UPDATE seq=VALUES(seq)",
                  (repo_key, str(issue_id), agent_type, int(seq), created_at or ""))
        return int(c.rowcount or 0)


def upsert_issue_agent_session(session_id: str, repo_key: str, agent_type: str,
                               issue_id: str, runtime_session_id: str = "",
                               session_engine: str = "", status: str = "active") -> dict[str, Any]:
    """Issue↔Agent 会话绑定 upsert（W2）：唯一键 (repo_key, agent_type, issue_id)。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE issue_agent_session SET runtime_session_id=%s, session_engine=%s, "
                  "status=%s, last_active_at=NOW() "
                  "WHERE repo_key=%s AND agent_type=%s AND issue_id=%s",
                  (runtime_session_id, session_engine, status, repo_key, agent_type,
                   str(issue_id)))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated", "id": session_id}
        try:
            c.execute("INSERT INTO issue_agent_session "
                      "(id, repo_key, agent_type, issue_id, runtime_session_id, session_engine, "
                      "status, last_active_at, created_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())",
                      (session_id, repo_key, agent_type, str(issue_id), runtime_session_id,
                       session_engine, status))
            return {"action": "inserted", "id": session_id}
        except Exception as exc:  # noqa: BLE001 - 并发撞唯一键：回退为更新
            log.info(f"issue agent session upsert raced ({session_id}): {exc}")
            c.execute("UPDATE issue_agent_session SET runtime_session_id=%s, session_engine=%s, "
                      "status=%s, last_active_at=NOW() "
                      "WHERE repo_key=%s AND agent_type=%s AND issue_id=%s",
                      (runtime_session_id, session_engine, status, repo_key, agent_type,
                       str(issue_id)))
            return {"action": "updated_after_conflict", "id": session_id}


def upsert_scene_category(name: str, slug: str, icon: str = "", order_num: int = 0,
                          is_active: int = 1, updated_by: str = "") -> dict[str, Any]:
    """场景分类 upsert（W2）：唯一键 slug；重放不新增行。"""
    from src.kernel.id_gen import uuid7_str

    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE scene_category SET name=%s, icon=%s, order_num=%s, is_active=%s, "
                  "updated_by=%s, updated_at=NOW() WHERE slug=%s",
                  (name, icon, int(order_num), int(is_active), updated_by, slug))
        if int(c.rowcount or 0) > 0:
            return {"action": "updated", "slug": slug}
        try:
            new_id = uuid7_str()
            c.execute("INSERT INTO scene_category "
                      "(id, name, slug, icon, order_num, is_active, created_by, updated_by, "
                      "created_at, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())",
                      (new_id, name, slug, icon, int(order_num), int(is_active), updated_by,
                       updated_by))
            return {"action": "inserted", "id": new_id}
        except Exception as exc:  # noqa: BLE001
            log.info(f"scene category upsert raced ({slug}): {exc}")
            c.execute("UPDATE scene_category SET name=%s, icon=%s, order_num=%s, is_active=%s, "
                      "updated_by=%s, updated_at=NOW() WHERE slug=%s",
                      (name, icon, int(order_num), int(is_active), updated_by, slug))
            return {"action": "updated_after_conflict", "slug": slug}


def record_event_skipped(repo_key: str, issue_id: str, event_type: str, reason: str,
                         detail: str = "") -> int:
    """记录被跳过的事件（W3 派生流水），返回新行 id。"""
    with db_registry.cursor("runtime") as c:
        c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail, "
                  "created_at) VALUES (%s, %s, %s, %s, %s, NOW())",
                  (repo_key, str(issue_id), event_type, reason, detail))
        return int(getattr(c, "lastrowid", 0) or 0)


# ---------- P3.5：mgmt 进程读运行域会话/分类（读路径接口化） ----------

_CONV_COLS = ("id", "user_id", "agent_session_id", "runtime_session_id", "user_gitcode_token",
              "repo_key", "im_channel_id", "title", "status", "created_at", "updated_at",
              "conv_type", "issue_number", "deleted_at", "deleted_by")


def list_user_conversations(user_id: int, repo_key: str = "", limit: int = 20) -> list[dict]:
    """按用户列会话（替代 mgmt/kernel 直读 chat_conversations），列与语义同 kernel 版。"""
    sql = (f"SELECT {', '.join(_CONV_COLS)} FROM chat_conversations "
           "WHERE user_id=%s AND deleted_at IS NULL")
    args: list[Any] = [user_id]
    if repo_key:
        sql += " AND repo_key=%s"
        args.append(repo_key)
    sql += " ORDER BY updated_at DESC LIMIT %s"
    args.append(max(1, min(int(limit), 200)))
    with db_registry.cursor("runtime") as c:
        c.execute(sql, tuple(args))
        rows = _rows(c)
    return [{
        "id": r["id"], "user_id": r["user_id"], "agent_session_id": r["agent_session_id"] or "",
        "runtime_session_id": r["runtime_session_id"] or "",
        "user_gitcode_token": r["user_gitcode_token"] or "", "repo_key": r["repo_key"] or "",
        "im_channel_id": r["im_channel_id"], "title": r["title"], "status": r["status"],
        "created_at": r["created_at"], "updated_at": r["updated_at"],
        "conv_type": r["conv_type"] or "general", "issue_number": r["issue_number"] or 0,
        "deleted_at": r["deleted_at"], "deleted_by": r["deleted_by"] or "",
    } for r in rows]


def get_scene_category(category_id: int) -> dict[str, Any] | None:
    """场景分类单条（替代 mgmt 直读 scene_category）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT id, name, slug, icon, order_num, is_active FROM scene_category "
                  "WHERE id=%s", (int(category_id),))
        rows = _rows(c)
    return rows[0] if rows else None


def list_scene_categories(active_only: bool = True) -> list[dict[str, Any]]:
    """场景分类列表（market/scene 列表页用）。"""
    sql = "SELECT id, name, slug, icon, order_num, is_active FROM scene_category"
    if active_only:
        sql += " WHERE is_active=1"
    sql += " ORDER BY order_num, id"
    with db_registry.cursor("runtime") as c:
        c.execute(sql)
        return _rows(c)


def list_featured_skills(ordered_ids: list[int] | None = None, limit: int = 5) -> list[dict[str, Any]]:
    """精选技能（is_featured=1 的 official 技能），排序与 mgmt 版一致。

    ordered_ids 非空时按其顺序（管理台排序），缺失的按 like_count 降序追加；
    为空时直接 like_count 降序。列与 mgmt `get_featured_skills` 完全一致。
    """
    cols = ("id", "skill_name", "display_name", "description", "agent_type",
            "is_featured", "like_count", "category_id",
            "cat_l1_id", "cat_l2_id", "tags", "summary")
    sel = f"SELECT {', '.join(cols)} FROM skill WHERE is_active=1 AND is_featured=1 AND scope='official'"
    out: list[dict[str, Any]] = []
    with db_registry.cursor("runtime") as c:
        if ordered_ids:
            ph = ",".join(["%s"] * len(ordered_ids))
            c.execute(f"{sel} AND id IN ({ph})", tuple(ordered_ids))
            rows = {r["id"]: r for r in _rows(c)}
            for item_id in ordered_ids:
                r = rows.get(int(item_id))
                if r:
                    out.append(_skill_row(r))
            if len(out) < limit:
                c.execute(f"{sel} AND id NOT IN ({ph}) ORDER BY like_count DESC", tuple(ordered_ids))
                out.extend(_skill_row(r) for r in _rows(c))
        else:
            c.execute(f"{sel} ORDER BY like_count DESC LIMIT %s", (max(1, int(limit)),))
            out = [_skill_row(r) for r in _rows(c)]
    return out[:max(1, int(limit))]


def _skill_row(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r["id"], "skill_name": r["skill_name"],
            "display_name": r["display_name"] or r["skill_name"],
            "description": r["description"] or "", "agent_type": r["agent_type"] or "",
            "is_featured": r["is_featured"], "like_count": r["like_count"],
            "category_id": r["category_id"] or 0,
            "cat_l1_id": r.get("cat_l1_id") or 0,
            "cat_l2_id": r.get("cat_l2_id") or 0,
            "tags": r.get("tags") or "",
            "summary": r.get("summary") or ""}


def list_active_credential_ids() -> list[int]:
    """active 凭据 id 列表（settings 设备/引擎列表的循环源，替代跨域裸 SQL）。"""
    with _any_cursor() as c:
        c.execute("SELECT id FROM runtime_credentials WHERE status='active' ORDER BY id DESC")
        return [r["id"] for r in _rows(c)]


def _norm_repo_keys(repo_keys) -> list[str]:
    """绑定集合归一：strip / 去空 / 去重（保序）。支持逗号/换行分隔的单串输入。"""
    from src.kernel.repo_key import to_repo_key

    out: list[str] = []
    for item in repo_keys or []:
        for part in str(item or "").replace("\n", ",").split(","):
            raw = part.strip()
            if not raw:
                continue
            try:
                key = to_repo_key(raw)
            except Exception:  # noqa: BLE001 - 脏值跳过，不阻断整批
                continue
            if key and key not in out:
                out.append(key)
    return out


def credential_repo_keys(credential_id: int) -> list[str]:
    """凭据的绑定仓库集合（平台前缀 repo_key，按写入顺序）。

    有效集合 = 绑定表 ∪ 主仓库（`runtime_credentials.repo_key` / `owner_id`）：
    存量单仓行即使回填未跑/迁移前读到，也等价返回单元素集合。
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return []
    with _any_cursor() as c:
        c.execute("SELECT repo_key FROM grape_t_runtime_credential_repos "
                  "WHERE credential_id=? ORDER BY seq, id", (cid,))
        bound = [str(r[0] or "") for r in (c.fetchall() or [])]
        c.execute("SELECT COALESCE(repo_key,''), COALESCE(owner_id,''), COALESCE(scope,'') "
                  "FROM runtime_credentials WHERE id=?", (cid,))
        row = c.fetchone()
    keys = [k for k in bound if k]
    if row and str(row[2] or "") == "repo":
        from src.kernel.repo_key import to_repo_key as _trk

        for raw in (row[0], row[1]):
            raw = str(raw or "").strip()
            if not raw:
                continue
            try:
                key = _trk(raw)
            except Exception:  # noqa: BLE001 - 脏值跳过，不阻断读取
                continue
            if key and key not in keys:
                keys.append(key)
    return keys


def credential_repo_set(credential_id: int) -> set[str]:
    """repo 档归属集合（裸仓名 ASCII 折叠）：绑定集合 ∪ 主仓库，归属判定的唯一归一入口。

    折叠走 ``repo_key_claim_fold``（只折 ASCII），与认领 SQL 的 ``LOWER(t.repo_key)``
    逐字节一致；``str.lower()`` 会把非 ASCII 大写也折掉，造出 SQL 不认的等价（Issue #7246）。

    读失败不吞：需要「回退主仓库单值 + 轮内缓存」的消费面用
    ``credential_repo_set_with_primary``。
    """
    return normalize_repo_names(credential_repo_keys(credential_id))


def normalize_repo_names(keys) -> set[str]:
    """repo_key 候选 → 裸仓名 ASCII 折叠集合（归一的唯一实现）。

    各消费面（含 queue_starve 的 resolver 注入形态）统一走这里，避免各自复写
    ``from_repo_key`` + strip + 折叠——写法分叉即口径分叉；折叠口径与认领 SQL 的
    ``LOWER`` 同源（Issue #7246）。
    """
    from src.kernel.repo_key import from_repo_key as _frk
    from src.kernel.repo_key import repo_key_claim_fold
    out: set[str] = set()
    for k in (keys or ()):
        name = repo_key_claim_fold((_frk(k) or "").strip())
        if name:
            out.add(name)
    return out


def credential_repo_set_with_primary(credential_id, owner_id,
                                     cache: dict | None = None,
                                     log_tag: str = "repo_set") -> set[str]:
    """repo 档归属集合（含主仓库兜底与轮级缓存）的唯一实现。

    分散实现「credential_repo_set ∪ 主仓库 + 读故障回退 + 轮级缓存」会让归一写法与
    空集合语义分叉，规则再调整漏一处即重现「预览命中、认领不到」。需要主仓库兜底 +
    读故障回退 + 轮级缓存的消费面（service._engine_scope_ok /
    engine_select._repo_scope_names / scene_precheck / mgmt scenes）统一走本出口；
    只需裸绑定集合的场景走 ``credential_repo_set``。

    - 归属 = `credential_repo_set(cid)` ∪ 主仓库（owner_id 裸名 ASCII 折叠）；
    - 读故障（DB_ERRORS）：回退主仓库单值 + error 级留痕（`log_tag` 标注调用面）；
    - 空集合语义：空 = 不属任何仓库（主仓库也解析不到时的形态），消费方统一走
      ``repo_set_excludes``——认领侧空候选收敛为 `IN (NULL)` 恒不命中，归属判定
      同义为排除，在唯一出口定义一次。
    - ``cache``：调用轮的 ``{credential_id: set}``，同轮多成员共享，绑定表每个
      凭据只读一次。
    """
    from src.kernel.repo_key import from_repo_key as _frk
    from src.kernel.db_errors import DB_ERRORS
    cid = int(credential_id or 0)
    if cache is not None and cid in cache:
        return cache[cid]
    own: set[str] = set()
    if cid:
        try:
            own = set(credential_repo_set(cid) or ())
        except DB_ERRORS as e:
            log.error(f"{log_tag}: repo set resolve failed cred={cid}: {e}")
    from src.kernel.repo_key import repo_key_claim_fold
    primary = repo_key_claim_fold((_frk(owner_id or "") or "").strip())
    if primary:
        own.add(primary)
    if cache is not None and cid:
        cache[cid] = own
    return own


def repo_set_excludes(own, repo_folded: str) -> bool:
    """repo 档归属的唯一判据：``repo_folded`` 是否被归属集合 ``own`` 排除。

    空集合视作「不属任何仓库」→ 排除：认领侧 ``_claim_repo_match`` 把空候选收敛为
    ``IN (NULL)``，不命中任何任务行，归属判定必须同义，否则预览/预检放行而认领不到。
    ``repo_folded`` 为空表示调用方没有仓库上下文，此维度不判定（返回 False）。
    """
    if not repo_folded:
        return False
    return repo_folded not in (own or ())


def credential_repo_map(credential_ids=None) -> dict[int, list[str]]:
    """批量取绑定集合（credential_id → [repo_key]），避免逐条 N+1。

    只返回绑定表里的行；主仓库兜底由调用方按 `repo_key`/`owner_id` 自行合并
    （`list_runtime_credentials` 已合并，settings 的 cred_map 复用它）。
    """
    ids = [int(x) for x in (credential_ids or []) if int(x or 0) > 0]
    out: dict[int, list[str]] = {}
    if not ids:
        return out
    chunks = [ids[i:i + 200] for i in range(0, len(ids), 200)]
    with _any_cursor() as c:
        for chunk in chunks:
            ph = ",".join(["?"] * len(chunk))
            c.execute("SELECT credential_id, repo_key FROM grape_t_runtime_credential_repos "
                      f"WHERE credential_id IN ({ph}) ORDER BY seq, id", tuple(chunk))
            for cid, key in (c.fetchall() or []):
                out.setdefault(int(cid), []).append(str(key or ""))
    return out


def set_credential_repos(credential_id: int, repo_keys, scope: str = "") -> list[str]:
    """全量替换凭据的绑定仓库集合（幂等），返回生效后的集合。

    - 归一：strip / 去空 / 去重（保序）；
    - `scope='repo'` 且集合非空 → 同步主仓库（`repo_key` 与 `owner_id` = 集合首个），
      使引擎注册/场景同步等单值消费方与集合一致；
    - 集合为空（或非 repo 作用域）→ 清空所有绑定行，主仓库保留不动：避免把
      repo 凭据改成「无主仓库」导致派发断链。
    """
    cid = int(credential_id or 0)
    keys = _norm_repo_keys(repo_keys)
    if cid <= 0:
        return []
    from src.kernel.id_gen import uuid7_str
    with _any_cursor(write=True) as c:
        if scope == "repo":
            c.execute("SELECT COALESCE(repo_key,''), COALESCE(owner_id,'') "
                      "FROM runtime_credentials WHERE id=?", (cid,))
            row = c.fetchone()
        else:
            row = None
        c.execute("DELETE FROM grape_t_runtime_credential_repos WHERE credential_id=?", (cid,))
        if scope == "repo":
            for _seq, key in enumerate(keys):
                c.execute("INSERT OR IGNORE INTO grape_t_runtime_credential_repos "
                          "(id, credential_id, repo_key, seq) VALUES (?,?,?,?)",
                          (uuid7_str(), cid, key, _seq))
            if keys:
                primary = keys[0]
                if not row or (row[0] or "", row[1] or "") != (primary, primary):
                    c.execute("UPDATE runtime_credentials SET repo_key=?, owner_id=? WHERE id=?",
                              (primary, primary, cid))
    return keys if scope == "repo" else []


def list_runtime_credentials(org_id: str = "", personal_org: bool = True) -> list[dict[str, Any]]:
    """凭据列表（不含 token_hash/明文）。非个人组织严格按 org_id 过滤，个人组织返回全部。

    返回列与 settings `list_runtime_credentials` 一致；repo_key 由调用方按需转显示值。
    `repo_keys` 为完整绑定集合（绑定表 ∪ 主仓库，Issue #5237）。
    """
    _base_cols = ("id, name, device_name, scope, owner_id, owner_name, status, "
                  "last_seen_at, created_at, repo_key")
    _where = ""
    args: list[Any] = []
    if org_id and not personal_org:
        _where = " WHERE org_id=?"
        args.append(org_id)
    with _any_cursor() as c:
        try:
            # 读侧列追加（P0 executor 预检）：cred_type/platform 是沙箱 Worker 的
            # 平台能力声明（admin 接入 Worker 时写 cred_type=sandbox + platform）。
            # 旧库未落列时退回基础列并置空串——能力字段缺失 = 不参与能力否决。
            c.execute(f"SELECT {_base_cols}, max_concurrent, cred_type, platform FROM runtime_credentials"
                      + _where + " ORDER BY id DESC", tuple(args))
            rows = _rows(c)
        except Exception:
            c.execute(f"SELECT {_base_cols} FROM runtime_credentials"
                      + _where + " ORDER BY id DESC", tuple(args))
            rows = _rows(c)
            for _r in rows:
                _r["max_concurrent"] = 0
                _r["cred_type"] = ""
                _r["platform"] = ""
    bound = credential_repo_map([r["id"] for r in rows])
    out = []
    for r in rows:
        primary = r["repo_key"] or ""
        keys = list(bound.get(int(r["id"]), []))
        if str(r["scope"] or "") == "repo":
            for raw in (primary, r["owner_id"] or ""):
                key = str(raw or "").strip()
                if key and key not in keys:
                    keys.append(key)
        out.append({"id": r["id"], "name": r["name"], "device_name": r["device_name"] or "",
                    "scope": r["scope"], "owner_id": r["owner_id"], "owner": r["owner_name"] or "",
                    "status": r["status"], "last_seen_at": r["last_seen_at"],
                    "created_at": r["created_at"], "repo_key": primary, "repo_keys": keys,
                    # P0 executor 预检：沙箱 Worker 的平台能力声明（空 = legacy 普通 Worker）
                    "cred_type": (r.get("cred_type") or "worker"),
                    "platform": (r.get("platform") or ""),
                    # worker 维度总并发上限（0 = 不限额）
                    "max_concurrent": int(r.get("max_concurrent") or 0)})
    return out


def count_online_engines_by_credential() -> dict[int, int]:
    """[Issue #4422 管理台] 按凭据聚合在线引擎数（credential_id → count）。

    供 mgmt 域管理台吊销面板展示「吊销会影响多少在线引擎」。跨域取数必须走
    本 public 原语（A11：mgmt 路由不得直开 runtime 域连接）；读路径用锁外
    只读连接 `read_cursor_for`（单库拓扑下不占进程级 db_lock，避免管理台
    刷新列表与写路径串行）。聚合失败返回空 dict；空 dict 与「确证 0 台」不可
    区分，调用方需自行决定口径。

    在线口径与设备卡片/派发同源：远端 = status 在线 + 心跳新鲜 + installed/healthy；
    本机（credential_id=0）= installed && healthy。仅看 status='online' 会把心跳已过期
    但 reaper 尚未翻牌的僵尸行算进在线数，造成概览与详情不一致。
    """
    from src.domains.runtime.engine.health import (
        derive_local_runtime_health,
        derive_runtime_health,
    )

    counts: dict[int, int] = {}
    try:
        if db_registry.db_lock_held():
            _ctx = db_registry.cursor_for("runtime")
        else:
            _ctx = db_registry.read_cursor_for("runtime")
        with _ctx as c:
            c.execute(
                "SELECT credential_id, status, healthy, installed, last_seen_at "
                "FROM agent_runtimes WHERE credential_id IS NOT NULL")
            rows = c.fetchall()
        for cid, status, healthy, installed, last_seen in rows:
            _cid = int(cid or 0)
            if _cid:
                _online = (derive_runtime_health(status or "offline", last_seen) == "online"
                           and bool(healthy) and bool(installed))
            else:
                _online = derive_local_runtime_health(bool(installed), bool(healthy)) == "online"
            if _online:
                counts[_cid] = counts.get(_cid, 0) + 1
    except Exception as e:  # noqa: BLE001 - 聚合失败不阻断列表展示
        log.warning("count_online_engines_by_credential failed: %s", e)
    return counts


_AUTOPILOT_EXEC_PAGE_COLS = (
    "e.id, e.task_id, e.status, e.retry_count, e.result, e.error, e.started_at, "
    "e.completed_at, e.created_at, e.agent_type, e.findings_json")
# 迁移兼容列白名单：v3.0 前的老库物理保留 / 新列未落时以空串占位（1054 → 500 的既有修复）。
# 列表达式只允许从本表挑，调用方不得传入列名；字典序即 SELECT 列序。
_AUTOPILOT_EXEC_COMPAT_COLS: dict[str, tuple[str, str]] = {
    "issue_number": ("e.issue_number", "'' AS issue_number"),
    "agent_task_id": ("e.agent_task_id", "'' AS agent_task_id"),
}
_AUTOPILOT_EXEC_FILTERS: dict[str, str] = {
    "task": "e.task_id=?",
    "status": "e.status=?",
}


def list_autopilot_executions(task_id: int | None = None, status: str = "",
                              limit: int = 50, offset: int = 0,
                              task_ids: set[int] | None = None) -> dict[str, Any]:
    """autopilot 执行记录分页读（**任意拓扑**；C2 表归运行域，mgmt 两条拓扑共用）。

    列口径与原 mgmt `list_executions` 兜底 SQL 一致（13 列，同序）；issue_number /
    agent_task_id 在旧库可能不存在，用 `SELECT * ... LIMIT 0` 的游标描述符在**本域连接**
    上探测后以空串占位（原实现是在 mgmt 连接上探测运行域表，三库拓扑下恒探测为空）。
    为什么不用 PRAGMA table_info：db_registry 的薄兼容游标只做方言翻译、不做 PRAGMA
    特判（那是 mysql_compat.Cursor 才有），直发 PRAGMA 在 MySQL 上会 1064；
    描述符探测两条后端一致。
    可变部分只有过滤组合与兼容列，二者都由本模块白名单给出，不接收调用方 SQL/列名。
    """
    lim = max(1, min(int(limit), 200))
    off = max(0, int(offset))
    conds, args = [], []
    if task_id is not None:
        conds.append(_AUTOPILOT_EXEC_FILTERS["task"])
        args.append(int(task_id))
    elif task_ids is not None:
        _ids = sorted({int(x) for x in task_ids})
        if not _ids:
            return {"executions": [], "total": 0, "limit": lim, "offset": off}
        conds.append("e.task_id IN (" + ",".join("?" * len(_ids)) + ")")
        args.extend(_ids)
    if status:
        conds.append(_AUTOPILOT_EXEC_FILTERS["status"])
        args.append(status)
    where = (" AND " + " AND ".join(conds)) if conds else ""
    with _any_cursor() as c:
        c.execute("SELECT * FROM autopilot_executions LIMIT 0")
        cols = {str(d[0] or "") for d in (getattr(c, "description", None) or [])}
        compat = ", ".join(present if name in cols else missing
                           for name, (present, missing) in _AUTOPILOT_EXEC_COMPAT_COLS.items())
        c.execute(f"SELECT {_AUTOPILOT_EXEC_PAGE_COLS}, {compat} "
                  f"FROM autopilot_executions e WHERE 1=1{where} "
                  f"ORDER BY e.id DESC LIMIT ? OFFSET ?", tuple(args + [lim, off]))
        rows = c.fetchall()
        c.execute(f"SELECT COUNT(*) FROM autopilot_executions e WHERE 1=1{where}", tuple(args))
        total_row = c.fetchone()
    keys = ("id", "task_id", "status", "retry_count", "result", "error", "started_at",
            "completed_at", "created_at", "agent_type", "findings_json", "issue_number",
            "agent_task_id")
    return {"executions": [dict(zip(keys, tuple(r))) for r in rows],
            "total": int(total_row[0]) if total_row else 0,
            "limit": lim, "offset": off}


def autopilot_execution_activity(task_ids) -> dict[int, list[dict]]:
    """autopilot task_id → 未收尾的执行事实（agent_task_id + 最近消息时间）。

    一次批量取回执行事实，避免逐仓、逐执行各打一次库。
    """
    ids = sorted({int(x) for x in (task_ids or []) if str(x).strip().isdigit()})
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(
            "SELECT task_id, agent_task_id, created_at FROM autopilot_executions "
            f"WHERE task_id IN ({ph}) AND status IN ('running', 'dispatched')",
            tuple(ids))
        rows = c.fetchall() or []
        agent_ids = [str(r[1]) for r in rows if r[1]]
        latest: dict[str, str] = {}
        if agent_ids:
            ph2 = ",".join(["?"] * len(agent_ids))
            c.execute(
                f"SELECT task_id, MAX(created_at) FROM task_messages "
                f"WHERE task_id IN ({ph2}) GROUP BY task_id",
                tuple(agent_ids))
            latest = {str(tid): str(stamp or "") for tid, stamp in (c.fetchall() or [])}
    out: dict[int, list[dict]] = {}
    for task_id, agent_task_id, created_at in rows:
        out.setdefault(int(task_id), []).append({
            "agent_task_id": str(agent_task_id or ""),
            "created_at": str(created_at or ""),
            "latest_message_at": latest.get(str(agent_task_id or ""), ""),
        })
    return out


def get_meta(key: str) -> str:
    """读 meta 配置值（不存在返回空串）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("SELECT value FROM meta WHERE `key`=%s", (key,))
        rows = _rows(c)
    return (rows[0]["value"] or "") if rows else ""


def set_meta_value(key: str, value: str) -> None:
    """写 meta 配置值（upsert，幂等）。"""
    with db_registry.cursor("runtime") as c:
        c.execute("UPDATE meta SET value=%s WHERE `key`=%s", (value, key))
        if not getattr(c, "rowcount", 0):
            try:
                c.execute("INSERT INTO meta (`key`, value) VALUES (%s, %s)", (key, value))
            except Exception:
                # 并发插入撞唯一键：再更新一次即可（幂等）
                c.execute("UPDATE meta SET value=%s WHERE `key`=%s", (value, key))


# ---------- P4 收口：任意拓扑可用的 runtime 基表原语 ----------
# 为什么需要这一组：mgmt 侧跨域读/写此前是「lib 优先 + 本地 SQL 兜底」，兜底 SQL 的
# 表名留在外域文件里 → 静态面恒计一处跨域引用（三库独立化棘轮的剩余项）。本组把同一段
# - 未配（单库 / sqlite / 测试拓扑）→ `kernel.domain_db` 回落进程主库。
# 只在自有 DSN 下可用；本组 SQL 一律**可移植方言**（`?` 占位符 / `INSERT OR IGNORE`），
# 两条连接都能执行，因此调用方不再需要在外域文件里留一份本地 SQL 兜底。
# 会话/消息列清单（具名查询共用；列序即调用方取值的下标，改动必须同步所有消费者）

_CONV_COLS_SQL = ", ".join(_CONV_COLS)
_MSG_COLS = "id, conversation_id, role, content, created_at, task_id, generate_status, deleted, plugins"

# failed-dispatch LIKE 谓词单源（候选查询与探针共用；漂移=短路漏扫）
_A2A_FAILED_DISPATCH_LIKE_PRED = (
    "result LIKE '%[dispatch_failed]%' OR result LIKE '%[a2a_dispatch_failed]%' "
    "OR result LIKE '%[a2a_dispatch_exception]%' "
    "OR result LIKE '%[a2a_queue_dispatch_failed]%' "
    "OR result LIKE '%[a2a_queue_dispatch_exception]%' "
    "OR result LIKE '%排队超时%' OR result LIKE '%队列超时%' "
    "OR result LIKE '%未被认领%' OR result LIKE '%queue_timeout%' "
    "OR result LIKE '%unclaimed%'")

_ANY_QUERIES: dict[str, str] = {
    # ── 节点 prompt policy 门禁累计量（insight/observability/node_policy.py）──
    # 独立指标表 grape_t_node_metrics 按 metric_key 存计数，join 凭据表取 host
    # 与 last_seen_at（失联陈旧判定）；worker 无 /metrics，心跳落库是唯一通路。
    "runtime_node_policy_metrics_rows": (
        "SELECT m.credential_id, rc.device_name, rc.name, m.metric_key,"
        " m.metric_value, rc.last_seen_at"
        " FROM grape_t_node_metrics m"
        " JOIN runtime_credentials rc ON rc.id = m.credential_id"
        " WHERE rc.status != 'revoked' AND m.metric_key LIKE 'policy_%'"),
    # ── 免鉴权健康端点的运行时就绪快照（insight/routes/health.py）──
    # `_READ_QUERIES` 里同名键是 %s 方言的 lib 专用版（单库拓扑经 db_registry.cursor
    # 会 RuntimeError）；这里登记的是**可移植**同名语句（零参数、任意拓扑）。
    "agent_runtimes_34b97d": (
        "SELECT name, status, healthy FROM agent_runtimes "
        "WHERE status='online' AND healthy=1 "
        "ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END "
        "LIMIT 1"),
    "agent_runtimes_total_count": "SELECT COUNT(*) FROM agent_runtimes",
    # 派发前 runtime_id 有效性校验（src/api/pipeline_executor.py）。
    # 列序/谓词照抄原直发句：只取 last_seen_at 一列，status 过滤留在 SQL（走既有索引）。
    # 心跳新鲜度的解释权在薄函数 runtime_heartbeat_alive_any（本域 parse_dt + 阈值）。
    "runtime_last_seen_online": (
        "SELECT last_seen_at FROM agent_runtimes WHERE id=? AND status='online'"),
    'chat_session_by_repo': 'SELECT id, event_history, runtime_session_id, status FROM chat_agent_session WHERE repo_key=?',
    'chat_session_insert': (
        "INSERT INTO chat_agent_session (id, repo_key, source, repository, status, event_history, "
        "created_at, last_active_at) VALUES (?,?,?,?,?,?,?,?)"),
    'chat_session_history_reset': 'UPDATE chat_agent_session SET event_history=? WHERE id=?',
    'chat_session_set_status': 'UPDATE chat_agent_session SET status=? WHERE id=?',
    'chat_session_update_state': (
        "UPDATE chat_agent_session SET event_history=?, status=?, runtime_session_id=?, "
        "last_active_at=? WHERE id=?"),
    'chat_session_update_state_noreid': (
        "UPDATE chat_agent_session SET event_history=?, status=?, last_active_at=? WHERE id=?"),
    'chat_config_row_canonical': (
        "SELECT id, runtime_id, skill, skill_id, COALESCE(engine_uid,'') FROM chat_agent_session "
        "WHERE id=? AND user_id=? AND (repo_key='' OR repo_key IS NULL)"),
    'chat_config_row_canonical_legacy': (
        "SELECT id, runtime_id, skill, skill_id FROM chat_agent_session "
        "WHERE id=? AND user_id=? AND (repo_key='' OR repo_key IS NULL)"),
    'chat_config_rows_by_user': (
        "SELECT id, runtime_id, skill, skill_id, COALESCE(engine_uid,'') FROM chat_agent_session "
        "WHERE user_id=? AND (repo_key='' OR repo_key IS NULL) "
        "ORDER BY last_active_at DESC, id DESC"),
    'chat_config_rows_by_user_legacy': (
        "SELECT id, runtime_id, skill, skill_id FROM chat_agent_session "
        "WHERE user_id=? AND (repo_key='' OR repo_key IS NULL) "
        "ORDER BY last_active_at DESC, id DESC"),
    'agent_runtime_name_by_uid': "SELECT name FROM agent_runtimes WHERE engine_uid=?",
    # uid 重解析需要同时拿到 id（回写 runtime_id）与 name（backend 派生）
    'agent_runtime_row_by_uid': "SELECT id, name FROM agent_runtimes WHERE engine_uid=?",
    # 声明插件 reconcile/信号比对需要的期望插件与角色标签（任意拓扑）。
    'agent_runtimes_plugin_state': (
        "SELECT desired_plugins, agent_tags FROM agent_runtimes WHERE id=?"),
    # 读路径 uid 重解析命中后回写配置行的 runtime_id。
    # CAS：带观测到的旧 runtime_id 守卫，防覆盖用户并发 upsert 写入的新值（0 行即放弃）。
    'chat_config_runtime_id_backfill': (
        "UPDATE chat_agent_session SET runtime_id=? WHERE id=? AND runtime_id=?"),
    'chat_config_upsert_uid': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, engine_uid, skill, "
        "skill_id, plugins, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_delete_others': (
        "DELETE FROM chat_agent_session WHERE user_id=? AND (repo_key='' OR repo_key IS NULL) AND id!=?"),
    # 旧库缺 plugins / engine_uid 列时的降级 upsert 变体
    'chat_config_upsert_uid_legacy': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, engine_uid, skill, "
        "skill_id, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_upsert_plugins': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, skill, "
        "skill_id, plugins, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    'chat_config_upsert': (
        "INSERT OR REPLACE INTO chat_agent_session (id, user_id, repo_key, runtime_id, skill, "
        "skill_id, plugins, created_at, last_active_at) "
        "VALUES (?,?,?,?,?,?,?,datetime('now'),datetime('now'))"),
    # 配置行插件回读（旧库缺列时由调用侧 except 降级空数组）
    'chat_config_plugins_by_row': (
        "SELECT plugins FROM chat_agent_session WHERE id=?"),
    'plugin_known_names': (
        "SELECT name FROM grape_t_plugin WHERE status='active' "
        "UNION SELECT name FROM grape_t_plugin_registry WHERE status='installed'"),
    'conversation_insert': (
        "INSERT INTO chat_conversations (id, user_id, agent_session_id, runtime_session_id, "
        "repo_key, im_channel_id, title, user_gitcode_token, conv_type, issue_number) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)"),
    # 软删除行（deleted_at 非空）不进入任何列表/业务键检索；按 id 的
    # conversation_by_id / conversation_owner / conversation_brief / conversation_touch
    # 仍可命中，供归属校验、审计与内部状态更新。
    'conversations_by_user_repo': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND repo_key=? AND deleted_at IS NULL "
        "ORDER BY updated_at DESC LIMIT ?"),
    'conversations_by_user': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND deleted_at IS NULL "
        "ORDER BY updated_at DESC LIMIT ?"),
    # 任务会话按业务键精确检索（不依赖「最近 N 条」窗口，走
    # idx_chat_conv_repo_issue 的部分唯一索引列序），供存在性判断与 1062 兜底共用。
    # 已软删的任务会话不再命中，避免 ensure 复用已删会话导致「删了又回来」。
    'conversation_by_repo_issue_type': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND repo_key=? AND issue_number=? AND conv_type=? "
        "AND deleted_at IS NULL LIMIT 1"),
    # 该 Issue 是否已有被软删的任务会话（任务中心跳转不再静默重建）。
    'conversation_deleted_by_repo_issue': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE user_id=? AND repo_key=? AND issue_number=? AND deleted_at IS NOT NULL LIMIT 1"),
    'conversation_by_id': f"SELECT {_CONV_COLS_SQL} FROM chat_conversations WHERE id=?",
    # 已软删的会话不再是 IM 接入点，未过滤时飞书消息仍会写入已删会话。
    'conversation_by_im_user': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE im_channel_id=? AND user_id=? AND deleted_at IS NULL "
        "ORDER BY updated_at DESC LIMIT 1"),
    'conversation_by_im': (
        f"SELECT {_CONV_COLS_SQL} FROM chat_conversations "
        "WHERE im_channel_id=? AND deleted_at IS NULL "
        "ORDER BY updated_at DESC LIMIT 1"),
    'conversation_brief': (
        "SELECT user_id, repo_key, conv_type, issue_number FROM chat_conversations WHERE id=?"),
    'conversation_owner': 'SELECT user_id FROM chat_conversations WHERE id=?',
    'conversation_touch': "UPDATE chat_conversations SET updated_at=datetime('now') WHERE id=?",
    'conversation_delete_by_im': 'DELETE FROM chat_conversations WHERE im_channel_id=?',
    'conversation_clear_im_channel': (
        "UPDATE chat_conversations SET im_channel_id='' WHERE im_channel_id=? AND id!=?"),
    'conversation_set_im_channel': "UPDATE chat_conversations SET im_channel_id=? WHERE id=?",
    # 软删（记录操作人/时刻）。任务会话同时把 conv_type 置为 'deleted'：
    # idx_chat_conv_repo_issue 的 WHERE 限定 conv_type='task'，置空该槽位后同一 Issue
    # 可再建新的任务会话（否则唯一索引会挡住重建，与「不静默重建」矛盾）。
    # 同时清空 im_channel_id：已删会话不再是 IM 接入点，保留旧指针会让飞书消息继续
    # 写入已删会话。仅对尚未删除的行生效（deleted_at IS NULL），重复删除幂等无副作用。
    'conversation_soft_delete': (
        "UPDATE chat_conversations SET "
        "deleted_at=datetime('now'), deleted_by=?, "
        "im_channel_id='', "
        "conv_type=CASE WHEN conv_type='task' THEN 'deleted' ELSE conv_type END, "
        "updated_at=datetime('now') "
        "WHERE id=? AND deleted_at IS NULL"),
    'message_insert_with_task': (
        "INSERT INTO chat_messages (conversation_id, role, content, task_id, generate_status, plugins) "
        "VALUES (?,?,?,?,?,?)"),
    'message_insert': (
        "INSERT INTO chat_messages (conversation_id, role, content, plugins) VALUES (?,?,?,?)"),
    'message_by_id': f"SELECT {_MSG_COLS} FROM chat_messages WHERE id=?",
    'message_recall': 'UPDATE chat_messages SET deleted=1 WHERE id=? AND deleted=0',
    # 任务维度取该轮全部消息（chat 任务状态/SSE 兜底：跨机器或进程重启后内存无常驻任务）
    # chat 配置面（引擎/技能下拉）：三张表都归 runtime，mgmt 进程直查会 1146 → 下拉永远空
    'runtime_credential_type_by_id': "SELECT cred_type FROM runtime_credentials WHERE id=?",
    # [DevBox 409 闸门修复 12-02] runtime_credentials 归 runtime 域：mgmt 的 devbox
    # 路由曾用 session_manager 直查本表——查的是 mgmt 库里的空影表，
    # 每用户一枚的上限闸永远放行（zjj 实测连发三枚）。改走本 public 面具名查询。
    # 复数版不带 LIMIT：闸门只限"自动换发"凭据，owner 名下全部 active 平台凭据
    # 都要取回，由 mgmt 侧按 relay 档案过滤（手动外部 Key 凭据不受限）。
    'active_sandbox_credentials_by_owner':
        "SELECT id FROM runtime_credentials WHERE owner_name=? AND cred_type='sandbox' "
        "AND platform=? AND status='active'",
    'active_sandbox_credentials_personal':
        "SELECT id FROM runtime_credentials WHERE owner_name=? AND cred_type='sandbox' "
        "AND platform=? AND status='active' AND COALESCE(scope,'') IN ('user','') "
        "ORDER BY id DESC",
    'active_sandbox_credentials_repo':
        "SELECT id FROM runtime_credentials WHERE owner_name=? AND cred_type='sandbox' "
        "AND platform=? AND status='active' AND scope='repo' ORDER BY id DESC",
    'runtime_credential_owner_by_id':
        "SELECT owner_name FROM runtime_credentials WHERE id=?",
    # mgmt 安装池建 host 行：uid 出库、id 只落本地外键（REQ-D01 注册幂等）。
    # 删除按 uid 兜底，供铸凭据后插入失败的回滚分支使用。
    'runtime_credential_id_by_uid':
        "SELECT id FROM runtime_credentials WHERE credential_uid=?",
    'runtime_credential_delete_by_uid':
        "DELETE FROM runtime_credentials WHERE credential_uid=?",
    'runtime_credential_brief_by_id':
        "SELECT name, scope FROM runtime_credentials WHERE id=?",
    # G-02（A11 裁定 2026-11-17：grape_t_cloud_sandboxes 归 runtime）：mgmt 吊销链 409 门禁
    # 的低频读点改走本 public 面。mgmt 侧禁止再直连该表（foreign_table_refs 收缩方向）。
    # [跨域拆解 2026-11-18] 原来的具名查询用子查询读 mgmt 的 sandbox_provider_config ——
    # 跨库必然失败（服务的是读，不是 DDL）。改为具名函数 cloud_sandboxes_active_count()，
    # provider 列表由 mgmt.public 提供，调用方编排。
    # G-02（A11）：runtime_credentials 归 runtime，mgmt 侧沙箱 Provider 端点族对它的
    # JOIN/子查询全部收敛为以下具名读（mgmt 库视图依赖随之消除，单库/三库均可移植）。
    # brief 全量 map：管理列表页单请求取一次，行数 = 凭据数（管理面小表）。
    'sandbox_provider_cred_brief_map': (
        "SELECT id, name, scope, owner_name, owner_id, repo_key FROM runtime_credentials"),
    'runtime_credential_owner_name_by_id': "SELECT owner_name FROM runtime_credentials WHERE id=?",
    'runtime_credential_scope_by_token': (
        "SELECT id, scope FROM runtime_credentials WHERE token_hash=? AND status='active'"),
    'runtime_credential_row_by_hash': (
        "SELECT id, name, device_name, status FROM runtime_credentials WHERE token_hash=?"),
    'runtime_credential_all_ids': "SELECT id FROM runtime_credentials",
    'runtime_credential_uid_by_id': "SELECT credential_uid FROM runtime_credentials WHERE id=?",
    'runtime_credential_status_seen_by_id':
        "SELECT status, last_seen_at FROM runtime_credentials WHERE id=?",
    'runtime_credential_id_uid_pairs': "SELECT id, credential_uid FROM runtime_credentials",

    'agent_runtime_online_by_cred': "SELECT 1 FROM agent_runtimes WHERE credential_id=? AND status='online' LIMIT 1",
    'chat_local_engines': (
        "SELECT id, name, version, COALESCE(host_name,'') FROM agent_runtimes "
        "WHERE credential_id=0 AND installed=1 AND healthy=1 ORDER BY id"),
    'chat_user_engines': (
        "SELECT ar.id, ar.name, ar.version, rc.device_name, rc.owner_name, rc.id "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE rc.scope = 'user' AND rc.status='active' AND rc.owner_name = ?"),
    # ↑ 降级契约（2026-11-16 E2E 回归实锤）：引擎列表 SQL 不硬引用
    # engine_uid——旧库缺列时整段查询塌空（backends=[]）。uid 统一由 chat.py 的
    # _ar_engine_uid(rid) 补（自带缺列/缺行降级 ''），单源同尺。
    'chat_engine_by_id': (
        "SELECT ar.name, ar.version, rc.device_name, rc.owner_name, ar.credential_id, rc.scope "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
        "WHERE ar.id=?"),
    # 指针外引擎反查 uid（chat 守卫口径：chat.py 不得直查 agent_runtimes，
    # 走本登记层；缺列/缺行由调用侧 except 降级 ''，旧库语义不变）
    'chat_engine_uid_by_id': (
        "SELECT COALESCE(engine_uid,'') FROM agent_runtimes WHERE id=?"),
    # 旧库降级路径（engine_uid 列未迁移时 get_chat_config 的 fallback 查询；
    # 与 chat_local_engines/chat_user_engines 同构、不含 engine_uid 列）
    'chat_local_engines_legacy': (
        "SELECT id, name, version, COALESCE(host_name,'') FROM agent_runtimes "
        "WHERE credential_id=0 AND installed=1 AND healthy=1 ORDER BY id"),
    'chat_user_engines_legacy': (
        "SELECT ar.id, ar.name, ar.version, rc.device_name, rc.owner_name, rc.id "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id=ar.credential_id "
        "WHERE rc.scope='user' AND rc.status='active' AND rc.owner_name = ?"),
    'chat_skill_id_scope': (
        "SELECT id FROM skill WHERE skill_name=? AND scope=? AND is_active=1 LIMIT 1"),
    'chat_skill_id_scope_owner': (
        "SELECT id FROM skill WHERE skill_name=? AND scope=? AND owner_id=? "
        "AND is_active=1 LIMIT 1"),
    'chat_skills_all': (
        "SELECT skill_name, display_name, description, skill_path, scope, COALESCE(owner_id,'') "
        "FROM skill WHERE is_active=1 AND agent_type='chat' ORDER BY scope, skill_name"),
    'chat_skill_scope_by_id': 'SELECT scope FROM skill WHERE id=? AND is_active=1',
    'messages_by_task': (
        # 列序固定（tests/arch/test_chat_domain_reads.py 守）：0=id 1=role
        # 2=generate_status 3=content 4=conversation_id；5=created_at 为本轮新增的
        # 末列（孤儿轮次时间兜底用，老消费者按下标取前 5 列不受影响）。
        "SELECT id, role, generate_status, content, conversation_id, created_at "
        "FROM chat_messages WHERE task_id=? ORDER BY id"),
    'message_recall_by_task': (
        "UPDATE chat_messages SET deleted=1 WHERE task_id=? "
        "AND role IN ('agent','assistant') AND deleted=0"),
    'message_user_deleted': (
        "SELECT deleted FROM chat_messages WHERE task_id=? AND role='user' "
        "ORDER BY id DESC LIMIT 1"),
    # 停止生成与撤回解耦——撤回靠 deleted，停止靠 generate_status=4
    # （4=中断/已停止）。归属主控轮询与 agent 收尾都读这一份共享标记，跨主控可见。
    # 两个标记同一行，合并读取避免流式循环每事件两次查库。
    'message_user_state': (
        "SELECT deleted, generate_status FROM chat_messages WHERE task_id=? AND role='user' "
        "ORDER BY id DESC LIMIT 1"),
    'message_user_stop_by_task': (
        "UPDATE chat_messages SET generate_status=4 "
        "WHERE task_id=? AND role='user' AND deleted=0 AND generate_status=1 "
        "AND NOT EXISTS (SELECT 1 FROM (SELECT task_id, role, generate_status FROM chat_messages) m "
        "WHERE m.task_id=? AND m.role IN ('agent','assistant') "
        "AND m.generate_status IN (2,3))"),
    'messages_page_before': (
        f"SELECT {_MSG_COLS} FROM chat_messages WHERE conversation_id=? AND id<? "
        "AND deleted=0 ORDER BY id DESC LIMIT ?"),
    'messages_page': (
        f"SELECT {_MSG_COLS} FROM chat_messages WHERE conversation_id=? "
        "AND deleted=0 ORDER BY id DESC LIMIT ?"),
    'repo_im_delete_by_app': 'DELETE FROM repo_im_group_binding WHERE im_app_id=?',
    'bot_seen_delete_by_app': 'DELETE FROM bot_seen_messages WHERE app_id=?',
    'repo_im_flags_latest': (
        'SELECT auto_impl_enabled, notify_enabled FROM repo_im_group_binding '
        'ORDER BY id DESC LIMIT 1'),
    'repo_im_set_notifications': (
        'UPDATE repo_im_group_binding SET auto_impl_enabled=?, notify_enabled=?'),
    'repo_im_auto_impl': 'SELECT auto_impl_enabled FROM repo_im_group_binding WHERE repo_key=?',
    'repo_im_set_auto_impl': (
        'UPDATE repo_im_group_binding SET auto_impl_enabled=? WHERE repo_key=?'),
    'repo_im_notify': 'SELECT notify_enabled FROM repo_im_group_binding WHERE repo_key=?',
    'repo_im_set_notify': 'UPDATE repo_im_group_binding SET notify_enabled=? WHERE repo_key=?',
    'repo_im_binding_upsert': (
        "INSERT INTO repo_im_group_binding (im_provider, im_chat_id, repo_key, source, bind_by, "
        "im_app_id) VALUES ('feishu',?,?,?,?,?) "
        "ON CONFLICT(im_provider, im_chat_id, im_app_id) DO UPDATE SET "
        "repo_key=excluded.repo_key, source=excluded.source, bind_by=excluded.bind_by, "
        "im_app_id=excluded.im_app_id"),
    'issue_processing_by_conversation': (
        "UPDATE issue SET status='processing' WHERE conversation_id=? AND user_id=? "
        "AND status='active'"),
    'issue_processing_by_number': (
        "UPDATE issue SET status='processing' WHERE repo_key=? AND issue_number=? AND user_id=? "
        "AND status='active'"),
    'issue_clear_conversation_ref': (
        "UPDATE issue SET conversation_id='' WHERE conversation_id=?"),
    'agent_type_enable': 'SELECT enable FROM agent_type WHERE agent_type=?',
    'devops_agent_session_row': 'SELECT id, runtime_session_id, status, last_active_at, enable, engine_uid FROM devops_agent_session WHERE repo_key=? AND agent_type=?',
    'devops_agent_session_row_legacy': 'SELECT id, runtime_session_id, status, last_active_at, enable FROM devops_agent_session WHERE repo_key=? AND agent_type=?',
    'devops_agent_sessions_by_repo': 'SELECT id, agent_type, runtime_id, runtime_session_id, status, last_active_at, enable FROM devops_agent_session WHERE repo_key=? ORDER BY agent_type',
    # 幂等：ensure_agent_session 语义是「已存在则不动」，SQL 必须带 OR IGNORE
    #（与本文件 devops_agent_session_insert_vod 及历史 INSERT IGNORE 对齐）。
    # 曾退化成普通 INSERT：重复建同一会话直接撞主键抛异常，而调用方按 0/1 语义处理，
    # 于是「幂等建会话」在最需要幂等的抢占/重放路径上表现为失败。
    'devops_agent_session_insert': "INSERT OR IGNORE INTO devops_agent_session (id, repo_key, agent_type, runtime_id, skill, skill_id, repo_gitcode_token, status, enable, subscribe_events, last_active_at) VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))",
    'devops_agent_session_delete_by_repo_agent': 'DELETE FROM devops_agent_session WHERE repo_key=? AND agent_type=?',
    'devops_agent_session_delete_by_repo': 'DELETE FROM devops_agent_session WHERE repo_key=?',
    # ── 飞书扫码 onboarding 换绑清理（mgmt/routes/feishu_onboard.py）───────────
    # 三张表（chat_conversations / vod_conversations / devops_agent_session）全归本域。
    # 原调用点是「lib 可用走 lib（%s 具名查询）+ 否则本地兜底 SQL 打进程主库」，
    # 兜底 SQL 才是跨域统计来源；三库拓扑下兜底侧必 1146（视图 0）。
    # 语句与改造前兜底 SQL 逐字一致（列序/谓词/无 ORDER·LIMIT），只换 `?` 占位符；
    # INSERT 用 OR IGNORE 与 lib 侧 `ensure_agent_session` 的 INSERT IGNORE 对齐。
    "conversation_delete_by_im_channel": (
        "DELETE FROM chat_conversations WHERE im_channel_id=?"),
    "vod_conversation_delete_by_session": (
        "DELETE FROM vod_conversations WHERE agent_session_id=?"),
    "devops_agent_session_insert_vod": (
        "INSERT OR IGNORE INTO devops_agent_session "
        "(id, repo_key, agent_type, status, last_active_at) "
        "VALUES (?,?,'vod',?,datetime('now'))"),
    # ── 账号删除级联（mgmt/admin/cooldown.py 匿名化；outbox user_rows_purge 重放）──
    # 四表全归本域。原实现是 mgmt 侧在**同一个事务**里逐表 DELETE，兜底 SQL 才是
    # 跨域统计来源；三库拓扑下兜底侧打 mgmt 进程库必 1146（视图 0）。
    # 语句与改造前兜底 SQL 逐字一致（表名/谓词不变），只换 `?` 占位符。
    "user_purge_agent_tasks": "DELETE FROM agent_tasks WHERE user_id=?",
    "user_purge_chat_agent_session": "DELETE FROM chat_agent_session WHERE user_id=?",
    "user_purge_chat_conversations": "DELETE FROM chat_conversations WHERE user_id=?",
    "user_purge_issue": "DELETE FROM issue WHERE user_id=?",
    'agent_runtime_engine_uid_by_id': 'SELECT engine_uid FROM agent_runtimes WHERE id=?',
    'agent_runtime_snapshot_by_id': 'SELECT engine_uid, COALESCE(display_name, name), name FROM agent_runtimes WHERE id=?',
    'devops_agent_session_insert_uid': "INSERT OR IGNORE INTO devops_agent_session (id, repo_key, agent_type, runtime_id, engine_uid, skill, skill_id, repo_gitcode_token, status, enable, subscribe_events, last_active_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
    'agent_runtime_name_by_id': 'SELECT name FROM agent_runtimes WHERE id=?',
    'issue_card_row': 'SELECT stage, owner_agent, a2a_seq, updated_at, assignee, scene_id, scene_user_id, parent_issue_id, is_subtask_mode, allow_scene_override, carried_context, status FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_carried_context_row': 'SELECT carried_context FROM issue WHERE repo_key=? AND issue_number=?',
    # 派发身份：Issue 创建人的 Grape user_id（跨域只读，四进程都读 owner 库权威行）
    'issue_owner_context_row': 'SELECT user_id, org_id FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_card_exists': 'SELECT id FROM issue WHERE repo_key=? AND issue_number=?',
    'issue_other_repo_by_number': (
        'SELECT repo_key FROM issue WHERE issue_number=? AND repo_key<>? '
        'AND substr(repo_key, 1, ?) = ? LIMIT 1'),
    'autopilot_execution_brief': 'SELECT id, task_id FROM autopilot_executions WHERE id=?',
    'autopilot_execution_findings': (
        'SELECT task_id, findings_json FROM autopilot_executions WHERE id=?'),
    # 建档显式写入 stage（原列清单缺失 → 无有效默认值落 NULL，
    # 导致 /mine 出口逐行归一 WARNING）。合成 ident 固定 synthetic/pr，真实卡 issue。
    'issue_card_ensure_insert_plain': (
        # /：建档最小行显式写 stage（合成卡 synthetic/pr，真实卡 vod），
        # 由 ensure_issue_card 传参决定；此前不写该列 → 存量库无 DB 默认值 → 落 NULL。
        # 最小行携带建单已知的 title/task_description/created_by——ensure_issue_task
        # 复用分支不回填 description、created_by 只在空值时补写，二者须在建行时落定。
        "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, stage, title, task_description, created_by) "
        "VALUES (?,?,?,?,'active',?,?,?,?)"),
    'issue_state_legacy_row': 'SELECT id, stage, owner_agent, a2a_seq, updated_at, assignee, scene_id, scene_user_id, parent_issue_id, is_subtask_mode, allow_scene_override FROM issue_state WHERE repo_key=? AND issue_id=?',
    'issue_children_by_parent': 'SELECT issue_number, stage, owner_agent FROM issue WHERE repo_key=? AND parent_issue_id=? ORDER BY issue_number',
    'issue_release_children': "SELECT id, issue_number, title, status, stage, release_candidate_sha, release_target_env, release_evidence_ref, release_result, release_failure_reason, release_approved_by, release_approved_at, created_at, completed_at FROM issue WHERE repo_key=? AND parent_issue_number=? AND release_target_env != '' ORDER BY id DESC",
    'issue_status_sync': "UPDATE issue SET status=? WHERE repo_key=? AND issue_number=? AND status NOT IN ('completed','cancelled','awaiting_input','pending_review','failed')",
    'issue_agent_session_row': 'SELECT id, runtime_session_id, status, last_active_at, session_engine FROM issue_agent_session WHERE repo_key=? AND agent_type=? AND issue_id=?',
    'issue_agent_session_insert': 'INSERT INTO issue_agent_session (id, repo_key, agent_type, issue_id, runtime_session_id, session_engine, status, last_active_at) VALUES (?,?,?,?,?,?,?,?)',
    'issue_agent_sessions_by_repo': 'SELECT id, repo_key, agent_type, issue_id, runtime_session_id, status, last_active_at, created_at FROM issue_agent_session WHERE repo_key=? ORDER BY last_active_at DESC',
    'issue_agent_sessions_by_repo_agent': 'SELECT id, repo_key, agent_type, issue_id, runtime_session_id, status, last_active_at, created_at FROM issue_agent_session WHERE repo_key=? AND agent_type=? ORDER BY last_active_at DESC',
    'issue_agent_session_delete_by_repo': 'DELETE FROM issue_agent_session WHERE repo_key=?',
    "meta_value": "SELECT value FROM meta WHERE key=?",
    "meta_count": "SELECT COUNT(*) FROM meta WHERE key=?",
    "devops_agent_session_repo_token": (
        "SELECT repo_gitcode_token FROM devops_agent_session "
        "WHERE repo_key=? AND repo_gitcode_token IS NOT NULL AND repo_gitcode_token!='' LIMIT 1"),
    "scene_categories_active": (
        "SELECT id, name, slug, icon, order_num FROM scene_category "
        "WHERE is_active=1 ORDER BY order_num"),
    "scene_category_row": "SELECT id, name, slug, icon FROM scene_category WHERE id=?",
    "runtime_credentials_all": (
        "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, "
        "last_ip, repo_key, org_id, spec, cred_type, platform, max_concurrent "
        "FROM runtime_credentials"),
    "runtime_credentials_active_ids": (
        "SELECT id FROM runtime_credentials WHERE status='active' ORDER BY id DESC"),
    "runtime_credentials_list": (
        "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, "
        "created_at, repo_key, max_concurrent FROM runtime_credentials ORDER BY id DESC"),
    "runtime_credentials_by_org": (
        "SELECT id, name, device_name, scope, owner_id, owner_name, status, last_seen_at, "
        "created_at, repo_key, max_concurrent FROM runtime_credentials "
        "WHERE org_id=? ORDER BY id DESC"),
    "runtime_credential_exists": "SELECT id FROM runtime_credentials WHERE id=?",
    "runtime_credential_name_status": "SELECT name, status FROM runtime_credentials WHERE id=?",
    # 本机指标上报（api/server_tasks.py 的 insight 进程 15s 心跳）：
    # 原实现在 insight 进程库里直查/直写 runtime 表 → 三库拓扑 1146 被 except 吞成
    # 「register/upload failed」，本机 device 常量从未登记也从未刷新。
    "runtime_credential_device_id": (
        "SELECT id FROM runtime_credentials WHERE device_name=? AND scope='global'"),
    "runtime_credential_register_device": (
        "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, status, last_ip) "
        "VALUES (?, ?, ?, 'global', 'active', ?)"),
    "runtime_credential_touch_device": (
        "UPDATE runtime_credentials SET last_seen_at=?, last_ip=?, cpu_percent=?, "
        "memory_percent=?, disk_percent=?, tmp_percent=?, bandwidth_percent=?, "
        "bandwidth_mbps=?, load_avg=? WHERE device_name=? AND scope='global'"),
    "runtime_credential_owner_status": (
        "SELECT owner_name, status FROM runtime_credentials WHERE id=?"),
    # [架构守护 3.0 · A11] mgmt 审计旧值取数收敛为 runtime 具名查询，
    # 禁止 mgmt 路由 db.cursor() 直连 runtime 表（三库拓扑下读不到且形成跨域通道）。
    "runtime_credential_max_concurrent": (
        "SELECT COALESCE(max_concurrent, 0) FROM runtime_credentials WHERE id=?"),
    # 绑定集合变更端点需要 scope/归属/状态一次取（mgmt 不直连 runtime 表）
    "runtime_credential_scope_owner_status": (
        "SELECT scope, owner_name, status FROM runtime_credentials WHERE id=?"),
    "runtime_credential_owner_name": "SELECT owner_name FROM runtime_credentials WHERE id=?",
    "runtimes_by_credential_full": (
        "SELECT id, name, version, healthy, installed, status, last_seen_at, local_skills, "
        "skill_scan_result, worker_version, scene_tags, alias "
        "FROM agent_runtimes WHERE credential_id=?"),
    "runtime_exists_any": "SELECT 1 FROM agent_runtimes WHERE id=?",
    # F3：api 层鉴权（require_runtime_owner_or_admin）读运行域归属的具名查询，
    # 收敛 `agent_runtimes←api` / `runtime_credentials←api` 的裸 SQL 跨域引用。
    "runtime_credential_ref_any": "SELECT credential_id FROM agent_runtimes WHERE id=?",
    "runtime_credential_owner_org_any": (
        "SELECT COALESCE(owner_name,''), COALESCE(org_id,'') FROM runtime_credentials WHERE id=?"),
    "runtimes_for_instance_scan": (
        "SELECT ar.id, ar.name, ar.credential_id, rc.device_name, rc.status "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "ORDER BY CASE WHEN ar.credential_id = 0 OR rc.status IS NULL OR rc.status = 'active' "
        "THEN 0 ELSE 1 END, ar.id"),
    "runtimes_for_instance_scan_scope": (
        "SELECT ar.id, ar.name, ar.credential_id, rc.device_name, rc.status "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ar.scope = ? "
        "ORDER BY CASE WHEN ar.credential_id = 0 OR rc.status IS NULL OR rc.status = 'active' "
        "THEN 0 ELSE 1 END, ar.id"),
    "runtime_credential_id": "SELECT credential_id FROM agent_runtimes WHERE id=?",
    "runtime_credential_scope": "SELECT scope FROM runtime_credentials WHERE id=?",
    "runtime_credentials_scope_owner": (
        "SELECT scope, owner_name FROM runtime_credentials WHERE id=?"),
    "runtime_credentials_name_device": (
        "SELECT name, device_name FROM runtime_credentials WHERE id=?"),
    "skill_exists_active": "SELECT 1 FROM skill WHERE id=? AND is_active=1",
    # skills search 的取数覆盖 repo/user 档。授权不在语句里写第二套归属
    # 规则——调用侧逐行过 `_skill_read_access`（repo 档即 `_skill_repo_readable`），
    # 这里只负责把判定所需的 scope/owner_id/created_by 随行取回。official 行排最前，
    # 保持「按名精确命中官方」的既有结果顺序。
    "skill_scope_exact": (
        "SELECT id, skill_name, display_name, description, agent_type, category_id, "
        "scope, owner_id, created_by FROM skill "
        "WHERE is_active=1 AND scope IN ('official','repo','user') "
        "AND (skill_name=? OR display_name=?) "
        "ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, skill_name"),
    "skill_scope_all": (
        "SELECT id, skill_name, display_name, description, agent_type, category_id, "
        "scope, owner_id, created_by FROM skill "
        "WHERE is_active=1 AND scope IN ('official','repo','user') "
        "ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, "
        "agent_type, skill_name"),
    "skill_official_summary_rows": (
        "SELECT id, skill_name, description, summary FROM skill "
        "WHERE is_active=1 AND scope='official' ORDER BY agent_type, skill_name"),
    "skill_detail_by_id": (
        "SELECT skill_name, display_name, description, agent_type, skill_path, scope, owner_id, id, "
        "is_featured, like_count, sub_scene, category_id, cat_l1_id, cat_l2_id, tags "
        "FROM skill WHERE id=? AND is_active=1"),
    "skill_detail_by_name": (
        "SELECT skill_name, display_name, description, agent_type, skill_path, scope, owner_id, id, "
        "is_featured, like_count, sub_scene, category_id, cat_l1_id, cat_l2_id, tags "
        "FROM skill WHERE skill_name=? AND is_active=1 "
        "AND (scope='official' OR (scope='user' AND owner_id=?) OR scope='repo') "
        "ORDER BY CASE scope WHEN 'user' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END, id DESC LIMIT 1"),
    "skill_path_owner_scope": (
        "SELECT skill_name, owner_id, skill_path, scope FROM skill WHERE id=? AND is_active=1"),
    "skill_meta_row": (
        "SELECT skill_name, scope, owner_id, agent_type, category_id, "
        "cat_l1_id, cat_l2_id, tags FROM skill WHERE id=? AND is_active=1"),
    # 批量概览重新生成的一次取数（列序与脚本 candidate_from_row 对齐）
    "skill_overview_candidates": (
        "SELECT id, skill_name, scope, owner_id, description, summary, intro_override, "
        "tags, custom_vars, cat_l1_id, cat_l2_id, agent_type, skill_path FROM skill "
        "WHERE is_active=1 ORDER BY scope, agent_type, skill_name"),
    "skill_created_by": "SELECT created_by FROM skill WHERE id=? AND is_active=1",
    "skill_name_path": "SELECT skill_name, skill_path FROM skill WHERE id=? AND is_active=1",
    "skill_repo_full_row": (
        "SELECT id, skill_name, agent_type, description, scope, owner_id, file_path, category_id "
        "FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? AND is_active=1 LIMIT 1"),
    "skill_name_path_scope": (
        "SELECT skill_name, skill_path, scope FROM skill WHERE id=? AND is_active=1"),
    # ── 技能显示名解析（src/api/skill_display.py 收口，）──
    # 调用方按回退链逐层查；列只有 display_name，列序与原 SQL 逐字一致。
    # user/repo 两档在原实现里是两条字面量 SQL，档位只是谓词值，合成一条参数化语句。
    "skill_display_name_by_id": (
        "SELECT display_name FROM skill WHERE id=? AND is_active=1"),
    "skill_display_name_by_scope": (
        "SELECT display_name FROM skill WHERE skill_name=? AND scope=? AND owner_id=? "
        "AND is_active=1 LIMIT 1"),
    "skill_active_display_rows": (
        "SELECT skill_name, display_name, scope, owner_id FROM skill WHERE is_active=1"),
    # ── 场景节点技能 scope 判定（src/api/scene_skill_scope.py）读路径收口 ──────
    # 原实现在 api 侧进程主库里直查 skill（归本域）：三库拓扑下 api 进程库没有该表
    # （视图 0 → 1146），两处调用都被 except 吞成「空 agent_type / 无改绑建议」。
    # 列序、谓词、CASE 优先级与原 SQL 逐字一致；`LIMIT ?` 绑定参数（SQLite / MySQL 8
    # 均支持绑定 LIMIT），不使用 MySQL 专有语法。
    "skill_agent_type_by_priority": (
        "SELECT agent_type FROM skill WHERE skill_name=? AND is_active=1 "
        "ORDER BY CASE WHEN scope='repo' AND owner_id=? THEN 0 "
        "WHEN scope='official' THEN 1 WHEN scope='repo' THEN 2 ELSE 3 END "
        "LIMIT 1"),
    "skill_rebind_candidates": (
        "SELECT id, skill_name, scope, agent_type FROM skill "
        "WHERE is_active=1 AND skill_name<>? AND "
        "((scope='repo' AND owner_id=?) OR scope='official') "
        "ORDER BY CASE scope WHEN 'repo' THEN 0 ELSE 1 END, skill_name LIMIT ?"),
    "skill_rebind_candidates_typed": (
        "SELECT id, skill_name, scope, agent_type FROM skill "
        "WHERE is_active=1 AND skill_name<>? AND "
        "((scope='repo' AND owner_id=?) OR scope='official') AND agent_type=? "
        "ORDER BY CASE scope WHEN 'repo' THEN 0 ELSE 1 END, skill_name LIMIT ?"),
    "devops_session_vod_id": (
        "SELECT id FROM devops_agent_session WHERE repo_key=? AND agent_type='vod'"),
    "agent_type_all": (
        "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, "
        "enable FROM agent_type ORDER BY order_num, agent_type"),
    "agent_type_row": (
        "SELECT agent_type, display_name, description, default_runtime_id, icon, order_num, "
        "enable FROM agent_type WHERE agent_type=?"),
    "runtime_name_cred": "SELECT name, credential_id FROM agent_runtimes WHERE id=?",
    "credential_device_name": "SELECT device_name FROM runtime_credentials WHERE id=?",
    "credential_name": "SELECT name FROM runtime_credentials WHERE id=?",
    "runtime_host_name": "SELECT host_name FROM agent_runtimes WHERE id=?",
    "skill_scope_by_id": "SELECT scope FROM skill WHERE id=? AND is_active=1",
    "skill_id_by_name_scope": (
        "SELECT id FROM skill WHERE skill_name=? AND scope=? AND is_active=1 LIMIT 1"),
    "vod_conv_rows_by_session": (
        "SELECT vc.im_chat_id, vc.im_channel_name, vc.runtime_session_id, vc.status, "
        "vc.last_active_at FROM vod_conversations vc WHERE vc.agent_session_id=? "
        "ORDER BY vc.last_active_at DESC"),
    "devops_session_reset_runtime_session": (
        "UPDATE devops_agent_session SET runtime_session_id='' WHERE repo_key=? AND agent_type=?"),
    # ── mgmt 反馈路由（routes/feedback.py）读路径收口 ──────────────────────────
    # 这些站点此前是「lib 有 DSN 才走 lib，否则本地兜底 SQL」，而兜底 SQL 才是
    # 跨域统计的来源。改成任意拓扑具名查询后，SQL 只在 runtime 侧留一份。
    # 列序与原 SQL 逐字一致（调用方按下标取值）。
    "skill_resolve_preferred": (
        "SELECT id, skill_name, scope FROM skill WHERE skill_name=? AND is_active=1 "
        "ORDER BY CASE scope WHEN 'official' THEN 0 WHEN 'repo' THEN 1 ELSE 2 END LIMIT 1"),
    "event_routing_payload": (
        "SELECT repo_key, issue_id, payload FROM events WHERE seq=? LIMIT 1"),
    "event_feedback_row": (
        "SELECT seq, repo_key, issue_id, agent_type, status, runtime, result "
        "FROM events WHERE seq=?"),
    "issue_id_by_repo_number": (
        "SELECT id FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1"),
    "task_latest_by_event": (
        "SELECT id, status, runtime_id, exit_code, started_at, completed_at, "
        "result_text, skill FROM agent_tasks WHERE event_seq=? "
        "ORDER BY created_at DESC LIMIT 1"),
    "task_brief_row": (
        "SELECT event_seq, agent_type, skill, runtime_id, repo_key "
        "FROM agent_tasks WHERE id=? LIMIT 1"),
    # 用量台账归属反查（insight/observability/llm_usage）：列序与调用方解包顺序逐字一致，
    # 不复制 insight 侧的任何解析口径（scene 归因留在调用方）。
    "task_attribution_by_id": (
        "SELECT repo_key, agent_type, runtime_id, user_id, issue_id "
        "FROM agent_tasks WHERE id=?"),
    "devops_session_runtime_id_by_repo_agent": (
        "SELECT runtime_id FROM devops_agent_session "
        "WHERE repo_key=? AND agent_type=? AND runtime_id>0 LIMIT 1"),
    "runtime_engine_attribution": (
        "SELECT ar.name, ar.credential_id, COALESCE(rc.device_name,''), "
        "COALESCE(rc.last_ip,''), COALESCE(ar.provider,'') "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
        "ON rc.id=ar.credential_id WHERE ar.id=?"),
    # 配置模型回落（老库可能无 model_name 列）：存在性探测在 owner 侧连接上做，
    # 调用方只拿「模型名或空串」，不再自己探测本域表结构。
    "agent_runtimes_model_name": "SELECT model_name FROM agent_runtimes WHERE id=?",
    "issue_status_by_repo_number": (
        "SELECT status FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1"),
    "issue_stage_by_repo_number": (
        "SELECT stage FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1"),
    "task_event_seq": "SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1",
    # dispatch_stalled 巡检候选（谓词/列序照抄原 api 侧 SQL，
    # 三库拓扑下由 _any_cursor 路由到 runtime 域；查询已按状态/语义收窄、
    # 不再用 LIMIT 截断，避免 7 天窗内早于上限的卡死事件被漏扫）。
    # 形态一：running + runtime 空 + 无任何 agent_tasks 行（真「没派出去」；
    # 有任务行的广播池排队属正常容量等待，不报）。
    "patrol_a2a_unclaimed_rows": (
        "SELECT e.seq, e.repo_key, e.issue_id, e.agent_type, e.status, e.runtime, "
        "e.result, e.payload, e.created_at, e.started_at, e.completed_at "
        "FROM events e LEFT JOIN agent_tasks t ON t.event_seq = e.seq "
        "WHERE e.event_type='a2a_event' AND e.status='running' "
        "AND (e.runtime IS NULL OR e.runtime='') AND t.id IS NULL "
        "ORDER BY e.seq DESC"),
    # 形态二/三：failed 且失败语义=派发失败/排队超时（结果文本已含
    # _fail_event 写入的 [code]；LIKE 预筛只用于减少跨库取数，最终归类仍在 patrol）。
    # LIKE 谓词提取为模块常量 _A2A_FAILED_DISPATCH_LIKE_PRED——
    # 候选查询与 events_probe_failed_dispatch 探针共用同一谓词（防双源漂移：
    # 探针谓词一旦与候选查询漂移，短路会把真候选判空=静默漏扫）。
    "patrol_a2a_failed_dispatch_rows": (
        "SELECT seq, repo_key, issue_id, agent_type, status, runtime, result, "
        "payload, created_at, started_at, completed_at FROM events "
        "WHERE event_type='a2a_event' AND status='failed' AND ("
        + _A2A_FAILED_DISPATCH_LIKE_PRED + ") "
        "ORDER BY seq DESC"),
    # ===== 巡检候选存在性探针（S53 短路判定唯一事实源）=====
    # 五路 LIMIT 1 有界索引查询（零候选轮次查询数=常量级，AC③）。形状与候选
    # 查询逐谓词一致（仅收列到主键 + LIMIT 1）；全部命中
    # idx_events_type_status_seq / idx_tasks_status_completed_id（EXPLAIN 可证）。
    "events_probe_unclaimed": (
        "SELECT e.seq FROM events e LEFT JOIN agent_tasks t ON t.event_seq = e.seq "
        "WHERE e.event_type='a2a_event' AND e.status='running' "
        "AND (e.runtime IS NULL OR e.runtime='') AND t.id IS NULL "
        "ORDER BY e.seq DESC LIMIT 1"),
    "events_probe_failed_dispatch": (
        "SELECT seq FROM events WHERE event_type='a2a_event' AND status='failed' "
        "AND (" + _A2A_FAILED_DISPATCH_LIKE_PRED + ") "
        "ORDER BY seq DESC LIMIT 1"),
    # completed 窗候选分页按复合游标 `(completed_at, id)` 排序，与
    # idx_tasks_status_completed_id 列序对齐（见下方 _MYSQL_INDEX_HINTS 与
    # tasks_completed_page 注释）——原 `id > ? ORDER BY id` 促使优化器改走
    # PRIMARY 区间扫描，每轮固定 ~100s。
    #
    # 探针**不要** ORDER BY（复审 Optional ④）：它只回答「窗内有没有候选」，排序
    # 对结论零信息量；而 TEXT 前缀索引（sub_part=191）满足不了
    # `ORDER BY completed_at, id`，MySQL 下等于对整窗做 filesort 取 1 行，成本落在
    # 每一轮（含零候选轮）的第一条探针上。无排序即索引区间首行即停。
    "tasks_probe_completed_cutoff": (
        "SELECT id FROM agent_tasks WHERE status='completed' AND completed_at > ? LIMIT 1"),
    "tasks_probe_completed_all": (
        "SELECT id FROM agent_tasks WHERE status='completed' AND id > ? "
        "ORDER BY id LIMIT 1"),
    # running/queued 探针与候选查询同款内嵌字面量口径（tasks_running_rows 先例；
    # sqlite mysql_compat 对 TEXT 等值的计划折叠一致，EXPLAIN 形状与候选查询可比）
    "tasks_probe_running": "SELECT id FROM agent_tasks WHERE status='running' LIMIT 1",
    "tasks_probe_queued": "SELECT id FROM agent_tasks WHERE status='queued' LIMIT 1",
    "task_recheck_row": (
        "SELECT completed_at, agent_type, result_text FROM agent_tasks WHERE id=?"),
    "event_payload_status_a2a": (
        "SELECT payload, status FROM events WHERE repo_key=? AND issue_id=? "
        "AND event_type='a2a_event'"),
    "event_a2a_created_agent": (
        "SELECT created_at, agent_type FROM events WHERE repo_key=? AND issue_id=? "
        "AND event_type='a2a_event' AND COALESCE(status,'') != 'failed'"),
    # A2A 派发门禁（api/a2a_dispatch_guard.py）读路径：events / event_skipped 归本域。
    # 列序与原 SQL 逐字一致（调用方按下标解包）；谓词/排序/条数上限照抄原语句。
    "a2a_window_dedup_rows": (
        "SELECT seq, created_at, status, scene_id, idempotency_key, payload, "
        "result, summary FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND agent_type=? ORDER BY seq DESC LIMIT 20"),
    "a2a_previous_event_row": (
        "SELECT seq, payload FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND agent_type=? AND seq<? ORDER BY seq DESC LIMIT 1"),
    "a2a_storm_event_times": (
        "SELECT created_at FROM events WHERE repo_key=? AND issue_id=? "
        "AND event_type='a2a_event' AND agent_type=? ORDER BY seq DESC LIMIT 50"),
    "a2a_storm_skip_rows": (
        "SELECT created_at, detail FROM event_skipped WHERE repo_key=? "
        "AND issue_id=? AND event_type='a2a_event' ORDER BY id DESC LIMIT 100"),
    "task_created_at_by_agent": (
        "SELECT created_at FROM agent_tasks WHERE repo_key=? AND issue_id=? AND agent_type=?"),
    "tasks_running_rows": (
        "SELECT id, repo_key, issue_id, agent_type, runtime_id, started_at, created_at, "
        "stream_ended FROM agent_tasks WHERE status='running'"),
    "tasks_queued_rows": (
        "SELECT id, repo_key, issue_id, agent_type, runtime_id, created_at "
        "FROM agent_tasks WHERE status='queued'"),
    "runtime_health_bits": (
        "SELECT credential_id, status, last_seen_at, installed, healthy "
        "FROM agent_runtimes WHERE id=?"),
    # 复合游标 `(completed_at, id)` + 同序列 ORDER BY —— 与
    # idx_tasks_status_completed_id(status, completed_at, id) 列序一致，消除
    # `ORDER BY id` 的 filesort（优化器此前为此改选 PRIMARY 区间扫描）。
    # 首屏游标取 (cutoff, '')：窗口谓词 completed_at > ? 仍在，保持原严格下界语义。
    "tasks_completed_page_cutoff": (
        "SELECT id, repo_key, issue_id, agent_type, completed_at FROM agent_tasks "
        "WHERE status='completed' AND completed_at > ? "
        "AND (completed_at > ? OR (completed_at = ? AND id > ?)) "
        "ORDER BY completed_at, id LIMIT ?"),
    "tasks_completed_page_all": (
        "SELECT id, repo_key, issue_id, agent_type, completed_at FROM agent_tasks "
        "WHERE status='completed' AND id > ? ORDER BY id LIMIT ?"),
    "runtime_instance_row": (
        "SELECT ar.name, rc.device_name, ar.credential_id "
        "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ar.id=?"),
    "engine_cap_flags": (
        "SELECT tag, priority, enabled FROM engine_capabilities "
        "WHERE runtime_id=? AND enabled=1 ORDER BY tag"),
    "engine_cap_tags_sorted": (
        "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 ORDER BY tag"),
    # 角色行统计（含 enabled=0）：管理台区分「从未配置」与「配过但全停用」
    "engine_caps_by_runtime": (
        "SELECT id, tag, priority, enabled, created_at, updated_at FROM engine_capabilities "
        "WHERE runtime_id=? ORDER BY tag"),
    # agent_runtimes UTC 口径迁移（启动期，逐行归一存量超前行）
    "runtime_utc_caliber_rows": "SELECT id, last_seen_at, updated_at FROM agent_runtimes",
    "runtime_set_timestamps": (
        "UPDATE agent_runtimes SET last_seen_at=?, updated_at=? WHERE id=?"),
    # api server_common 运维诊断（/healthz 表探活 + /health/realtime 全量统计）
    # 原 SQL 在 api 进程主库直发，三库拓扑下 api 库无 agent_tasks/agent_runtimes → 恒失败。
    "health_task_rows_total": "SELECT COUNT(*) FROM agent_tasks",
    "health_task_status_counts": "SELECT status, COUNT(*) FROM agent_tasks GROUP BY status",
    "health_task_inflight_count": (
        "SELECT COUNT(*) FROM agent_tasks WHERE status IN ('dispatched','running')"),
    "health_runtime_rows": "SELECT status, last_seen_at, credential_id FROM agent_runtimes",
    "obs_sampler_task_queued": (
        "SELECT COALESCE(agent_type,'unknown'), COUNT(*) FROM agent_tasks "
        "WHERE status='queued' GROUP BY agent_type"),
    "obs_sampler_task_running": (
        "SELECT COALESCE(agent_type,'unknown'), COUNT(*) FROM agent_tasks "
        "WHERE status IN ('dispatched','running') GROUP BY agent_type"),
    "obs_sampler_task_stuck": (
        "SELECT COALESCE(agent_type,'unknown'), COUNT(*) FROM agent_tasks "
        "WHERE status='running' AND started_at IS NOT NULL AND started_at < ? "
        "GROUP BY agent_type"),
    "skill_row_by_id": (
        "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, "
        "scope, owner_id, content_hash FROM skill WHERE id=? AND is_active=1"),
    "skill_by_name_scope": (
        "SELECT id, content_hash, file_path FROM skill WHERE skill_name=? AND scope=? LIMIT 1"),
    "skill_hash_by_key": (
        "SELECT id, content_hash, file_path, is_active FROM skill "
        "WHERE skill_name=? AND scope=? AND owner_id=? LIMIT 1"),
    "skill_hash_by_id": "SELECT id, content_hash, file_path, is_active FROM skill WHERE id=?",
    "skill_hashes_by_name_scope": (
        "SELECT owner_id, content_hash FROM skill WHERE skill_name=? AND scope=? AND is_active=1"),
    "skill_id_user_owner": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='user' AND owner_id=? AND is_active=1 "
        "LIMIT 1"),
    "skill_id_repo_owner": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? AND is_active=1 "
        "LIMIT 1"),
    "skill_id_official": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='official' AND is_active=1 LIMIT 1"),
    "skill_id_by_owner_scope": (
        "SELECT id, display_name FROM skill WHERE skill_name=? AND scope=? AND owner_id=? LIMIT 1"),
    "skill_display_names_by_scope": (
        "SELECT id, display_name FROM skill WHERE scope=? AND owner_id=? AND is_active=1"),
    "skill_display_names_by_official_scope": (
        "SELECT id, display_name FROM skill WHERE scope='official' AND is_active=1"),
    "skill_scope_repo_owner": (
        "SELECT id, owner_id FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? "
        "AND is_active=1 LIMIT 1"),
    "skill_scope_official": (
        "SELECT id FROM skill WHERE skill_name=? AND scope='official' AND is_active=1 LIMIT 1"),
    "skill_scope_user_any": (
        "SELECT id, owner_id FROM skill WHERE skill_name=? AND scope='user' AND is_active=1 "
        "LIMIT 1"),
    "skills_official_by_agent": (
        "SELECT id, skill_name, display_name, description, agent_type, skill_path, file_path, "
        "scope, owner_id, content_hash FROM skill "
        "WHERE agent_type=? AND is_active=1 AND scope='official' ORDER BY id"),
    "skills_user_by_owner": (
        "SELECT id, skill_name, agent_type, description, scope, owner_id, file_path, category_id "
        "FROM skill WHERE scope='user' AND owner_id=? ORDER BY id"),
    "skill_like_count": "SELECT like_count FROM skill WHERE id=?",
    "skill_repo_owner_prefix": (
        "UPDATE skill SET owner_id='gitcode:'||owner_id "
        "WHERE scope='repo' AND owner_id!='' AND owner_id NOT LIKE '%:%'"),
    "skill_obs_update": (
        "UPDATE skill SET file_path=?, display_name=?, agent_type=?, description=?, "
        "category_id=?, updated_by=?, is_active=1, content_hash=?, updated_at=datetime('now') "
        "WHERE id=?"),
    "skill_obs_insert": (
        "INSERT INTO skill (skill_name, display_name, description, agent_type, file_path, "
        "scope, owner_id, created_by, updated_by, is_active, category_id, content_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?,1,?,?)"),
    "skill_category_tags_update": (
        "UPDATE skill SET cat_l1_id=?, cat_l2_id=?, tags=?, updated_at=datetime('now') "
        "WHERE id=?"),
    "skill_scope_move_update": (
        "UPDATE skill SET scope=?, owner_id=?, file_path=?, updated_by=?, "
        "updated_at=datetime('now') WHERE id=?"),
    "skill_content_hash_update": (
        "UPDATE skill SET content_hash=?, updated_at=datetime('now') WHERE id=?"),
    "skill_row_create_ignore": (
        "INSERT OR IGNORE INTO skill (skill_name, display_name, description, agent_type, "
        "skill_path, scope, owner_id, created_by, updated_by) VALUES (?,?,?,?,?,?,?,?,?)"),
    "skill_like_inc": "UPDATE skill SET like_count=like_count+1 WHERE id=?",
    "skill_like_dec": "UPDATE skill SET like_count=like_count-1 WHERE id=?",
    "skill_detail_extra_by_id": (
        "SELECT summary, download_count, created_at, updated_at, created_by, updated_by "
        "FROM skill WHERE id=?"),
    "skill_summary_update": "UPDATE skill SET summary=?, updated_at=datetime('now') WHERE id=?",
    # 批量概览重新生成——单条 UPDATE 写整组概览字段，生成成功才调用，
    # 调用方传入未变化字段的现值，故未变化列不产生实际改动。
    "skill_overview_update": (
        "UPDATE skill SET description=?, summary=?, cat_l1_id=?, cat_l2_id=?, tags=?, "
        "intro_override=?, custom_vars=?, updated_at=datetime('now') WHERE id=?"),
    "skill_meta_patch_update": (
        "UPDATE skill SET description=?, agent_type=?, category_id=?, cat_l1_id=?, "
        "cat_l2_id=?, tags=?, summary=?, display_name=?, updated_by=?, "
        "updated_at=datetime('now') WHERE id=?"),
    "skill_download_inc": (
        "UPDATE skill SET download_count=COALESCE(download_count,0)+1 WHERE id=?"),
    "skill_intro_override_update": (
        "UPDATE skill SET intro_override=?, updated_at=datetime('now') WHERE id=?"),
    "skill_custom_vars_update": (
        "UPDATE skill SET custom_vars=?, updated_at=datetime('now') WHERE id=?"),
    "skill_custom_vars_by_id": "SELECT custom_vars FROM skill WHERE id=?",
    "skill_intro_override_by_id": (
        "SELECT intro_override FROM skill WHERE id=?"),
    "skill_version_latest": (
        "SELECT version, uploaded_at, uploaded_by, change_note FROM grape_t_skill_version "
        "WHERE skill_id=? ORDER BY uploaded_at DESC, id DESC LIMIT 1"),
    "skill_versions_by_skill": (
        "SELECT version, uploaded_at, uploaded_by, change_note FROM grape_t_skill_version "
        "WHERE skill_id=? ORDER BY uploaded_at DESC, id DESC"),
    "skill_version_insert": (
        "INSERT INTO grape_t_skill_version (id, skill_id, version, change_note, uploaded_at, uploaded_by) "
        "VALUES (?,?,?,?,?,?)"),
    "skill_file_delete_by_skill": "DELETE FROM grape_t_skill_file WHERE skill_id=?",
    "skill_file_insert": (
        "INSERT INTO grape_t_skill_file (id, skill_id, path, size) VALUES (?,?,?,?)"),
    "skill_files_by_skill": (
        "SELECT path, size FROM grape_t_skill_file WHERE skill_id=? ORDER BY path"),
    "skill_file_count": "SELECT COUNT(*) FROM grape_t_skill_file WHERE skill_id=?",
    "skill_comment_count": "SELECT COUNT(*) FROM grape_t_skill_comment WHERE skill_id=?",
    "skill_comments_page": (
        "SELECT id, user_id, user_name, content, created_at FROM grape_t_skill_comment "
        "WHERE skill_id=? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"),
    "skill_comment_insert": (
        "INSERT INTO grape_t_skill_comment (id, skill_id, user_id, user_name, content, created_at) "
        "VALUES (?,?,?,?,?,?)"),
    "skills_related_pool": (
        "SELECT id, skill_name, display_name, description, agent_type, scope, owner_id, tags, "
        "like_count, category_id, summary FROM skill "
        "WHERE is_active=1 AND id<>? ORDER BY like_count DESC, id DESC LIMIT "
        + str(_SKILL_RELATED_POOL_SIZE) + ""),
    "runtimes_all": (
        f"SELECT {', '.join(_RUNTIME_COLS)} FROM agent_runtimes ORDER BY name"),
    "runtimes_by_scope": (
        f"SELECT {', '.join(_RUNTIME_COLS)} FROM agent_runtimes "
        "WHERE scope=? AND (owner_id=? OR owner_id='') ORDER BY name"),
    "runtime_id_local_direct": (
        "SELECT id FROM agent_runtimes WHERE lower(name)=? AND credential_id=0 AND installed=1 "
        "ORDER BY id LIMIT 1"),
    "runtime_id_by_name_scope_owner": (
        "SELECT ar.id FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id=? "
        "AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') "
        "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1"),
    "runtime_id_by_name_scope_shared": (
        "SELECT ar.id FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id='' "
        "AND (ar.credential_id=0 OR rc.status IS NULL OR rc.status='active') "
        "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1"),
    # 开关开启（不识别本机引擎）时的同形变体——谓词与上面两条逐字一致，
    # 仅把本机直连行（credential_id=0）从可命中集合里摘掉，命名查询仍可回落到同名的
    # worker 行（而不是整条返回 None），保持「排除本机行」而非「禁用按名解析」。
    # 只登记有实际调用方的档位（`get_runtime_id_by_name` 的 owner 档，owner_id 参数化即
    # 覆盖 shared 形态）；无调用方的同形键不登记，避免三库拓扑下才暴露 KeyError 的死键。
    "runtime_id_by_name_scope_owner_excl_local": (
        "SELECT ar.id FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE lower(ar.name)=? AND ar.scope=? AND ar.owner_id=? "
        "AND ar.credential_id<>0 "
        "AND (rc.status IS NULL OR rc.status='active') "
        "ORDER BY CASE WHEN ar.status='online' THEN 0 ELSE 1 END, ar.last_seen_at DESC LIMIT 1"),
    "runtime_age": "SELECT MIN(updated_at) FROM agent_runtimes",
    "skill_update_content_hash": "UPDATE skill SET content_hash=?, file_path=? WHERE id=?",
    "skill_update_content_hash_only": "UPDATE skill SET content_hash=? WHERE id=?",
    "skill_delete_by_owner_scope": (
        "DELETE FROM skill WHERE skill_name=? AND scope=? AND owner_id=?"),
    "runtime_insert_default": (
        "INSERT INTO agent_runtimes (name, display_name, installed, cli_path, version, healthy, "
        "pip_package, scope, owner_id) VALUES (?,?,?,?,?,?,?,?,'')"),
    # meta 写
    # 单语句 upsert（2026-11-21）：存在性由主键回答，不靠 UPDATE 的 rowcount。
    # MySQL 的 UPDATE 返回「实际改变的行数」，同值重写 = 0 → 旧的两段式会误判
    # 「这行不存在」再去 INSERT → 1062 meta.PRIMARY（实测：每次启动刷一条）。
    # ON CONFLICT(key) 由方言层翻译成 ON DUPLICATE KEY UPDATE（mysql_compat）。
    # `key` 是 MySQL 保留字，列名必须加反引号（否则 1064 near '`key` UPDATE …'）；
    # 反引号在 SQLite 侧同样合法，一套 SQL 两边都能跑。
    "meta_upsert": "INSERT INTO meta (`key`, value) VALUES (?, ?) "
                   "ON CONFLICT(`key`) DO UPDATE SET value=excluded.value",
    "meta_upsert_update": "UPDATE meta SET value=? WHERE key=?",
    "meta_upsert_insert": "INSERT INTO meta (key, value) VALUES (?, ?)",
    "meta_insert_absent": "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
    # ── 引擎行 / 凭据单点读（kernel prompt_builder：本地性判定 + 引擎名注入）──
    # 原实现是两条单点查询（agent_runtimes → runtime_credentials），两表都属本域，
    # 合并成一次 LEFT JOIN：行不存在 → 无行（= 旧口径「查不到 runtime 即非本地」），
    # credential_id=0 / last_ip 前缀判定仍留在调用方（业务口径不是域数据口径）。
    "runtime_locality": (
        "SELECT ar.credential_id, rc.last_ip FROM agent_runtimes ar "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id WHERE ar.id=?"),
    "runtime_engine_name": "SELECT name FROM agent_runtimes WHERE id=?",
    # ── 任务轨迹重建（insight/observability/trace）：agent_tasks / task_messages ──
    # insight 是只读分析域，轨迹取数全归本域；列序与原 insight SQL 逐字一致
    # （调用方按下标/键取值）。动态 IN 列表由下方 owner 函数分块拼占位符，
    # 调用方只传 id 列表，不接触 SQL 片段。
    "trace_tasks_unstamped": (
        "SELECT id, repo_key, issue_id FROM agent_tasks "
        "WHERE trace_id IS NULL OR trace_id='' LIMIT ?"),
    "trace_task_stamp": "UPDATE agent_tasks SET trace_id=?, pipeline_trace_id=? WHERE id=?",
    "trace_task_trace_ids": "SELECT trace_id, pipeline_trace_id FROM agent_tasks WHERE id=?",
    "trace_task_messages": (
        "SELECT seq, type, tool, content, input_json, output, created_at "
        "FROM task_messages WHERE task_id=? ORDER BY seq LIMIT ?"),
    # agent_runtimes × runtime_credentials 两表同属本域，JOIN 留在 owner 侧一条查询；
    # 行不存在 → 无行（调用方回退 `#<id>`，属展示口径不是域数据口径）。
    "trace_runtime_label": (
        "SELECT COALESCE(NULLIF(r.name,''), NULLIF(r.provider,''), ''), "
        "COALESCE(rc.device_name, rc.name, '') FROM agent_runtimes r "
        "LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id WHERE r.id=?"),
    # ── 分布式锁（distributed_locks，本域基表；原 SQL 在 src/kernel/lock.py）──
    # 列序/谓词与原语句逐字一致：抢锁是「INSERT 冲突 → 查过期 → 条件 UPDATE」三步，
    # 由下方 acquire_distributed_lock 在同一事务内完成，调用方不再持有任何 SQL。
    "lock_insert": (
        "INSERT INTO distributed_locks (lock_key, holder, locked_at, expires_at, "
        "update_at, created_at) VALUES (?, ?, ?, ?, ?, ?)"),
    "lock_row": "SELECT holder, expires_at FROM distributed_locks WHERE lock_key=?",
    "lock_takeover": (
        "UPDATE distributed_locks SET holder=?, locked_at=?, expires_at=?, update_at=? "
        "WHERE lock_key=? AND expires_at < ?"),
    "lock_holder": "SELECT holder FROM distributed_locks WHERE lock_key=?",
    "lock_release": "DELETE FROM distributed_locks WHERE lock_key=? AND holder=?",
    "lock_renew": (
        "UPDATE distributed_locks SET expires_at=?, update_at=? "
        "WHERE lock_key=? AND holder=?"),
    "lock_cleanup": "DELETE FROM distributed_locks WHERE expires_at < ? AND holder != ?",
    "autopilot_executions_delete_by_task": "DELETE FROM autopilot_executions WHERE task_id=?",
    "autopilot_findings_set": "UPDATE autopilot_executions SET findings_json=? WHERE id=?",
    "autopilot_execution_findings_result": (
        "SELECT findings_json, result FROM autopilot_executions WHERE id=?"),
    "autopilot_execution_detail": (
        "SELECT task_id, findings_json, result, status FROM autopilot_executions WHERE id=?"),
    "skill_display_name_official": (
        "SELECT display_name FROM skill WHERE skill_name=? AND is_active=1 AND scope='official'"),
    # ── DevStage 环境凭据清理（mgmt/routes/devstage.py 跨域收口）──
    # 三张表（runtime_credentials / agent_runtimes / devops_agent_session）全归本域。
    # 列序/谓词与原语句逐字一致：健康注记取「未吊销」全量行（不过滤 active，与原口径同）；
    # 按 env 名定位凭据（创建环境时 name = env.name）。引擎行与会话摘绑的 IN 列表
    # 在函数内分块拼装，SQL 文本只留在本域。
    "credential_health_rows": (
        "SELECT name, status, last_seen_at FROM runtime_credentials WHERE status != 'revoked'"),
    "credential_id_by_name": "SELECT id FROM runtime_credentials WHERE name=?",
    # ── 分钟/小时指标桶取数（insight/observability/metric_rollup 跨域收口）──
    # agent_tasks / events / runtime_credentials 三张表全归本域（table_ownership.json）。
    # 列序/谓词与原 insight SQL 逐字一致（调用方按行下标取值，错位即静默串列），
    # 只把连接换成「任意拓扑」游标；`repo_key` 空值排除谓词照抄，不改口径。
    "rollup_task_counts_by_created": (
        "SELECT repo_key, status, COUNT(*) FROM agent_tasks"
        " WHERE created_at >= ? AND created_at < ?"
        " AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key, status"),
    "rollup_task_counts_by_completed": (
        "SELECT repo_key, status, COUNT(*) FROM agent_tasks"
        " WHERE completed_at >= ? AND completed_at < ?"
        " AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key, status"),
    "rollup_task_timeout_counts": (
        "SELECT repo_key, COUNT(*) FROM agent_tasks"
        " WHERE completed_at >= ? AND completed_at < ?"
        "   AND (status='timeout_failed'"
        "        OR (status='failed' AND (result_text LIKE ? OR errors LIKE ?)))"
        "   AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key"),
    "rollup_task_timing_rows": (
        "SELECT repo_key, created_at, started_at, completed_at FROM agent_tasks"
        " WHERE started_at >= ? AND started_at < ?"
        " AND repo_key IS NOT NULL AND repo_key != ''"),
    "rollup_event_cascade_counts": (
        "SELECT repo_key, COUNT(*) FROM events"
        " WHERE completed_at >= ? AND completed_at < ?"
        "   AND report_missing=1"
        "   AND repo_key IS NOT NULL AND repo_key != ''"
        " GROUP BY repo_key"),
    "rollup_online_credentials": (
        "SELECT COUNT(*) FROM runtime_credentials"
        " WHERE status != 'revoked' AND last_seen_at IS NOT NULL"
        " AND last_seen_at >= ?"),
    # ── 存量场景绑定修复（；api/scene_binding_repair.py 一次性迁移）──
    # issue 归本域；原实现在 api 进程主库直发 → 三库拆分后 1146，修复扫描静默归零。
    # 列序/谓词逐字照抄；写语句走 CAS（scene_id 仍是旧值才改），与原
    # `UPDATE ... WHERE id=? AND scene_id=?` 同一并发口径。
    "issue_bound_scene_rows": (
        "SELECT id, repo_key, issue_number, scene_id FROM issue WHERE scene_id != ''"),
    "issue_scene_set_cas": "UPDATE issue SET scene_id=? WHERE id=? AND scene_id=?",
    # ── VCS 编号索引（api/issue_vcs_index.py 台账读写）─────────────
    # issue 归本域；原实现在 api 进程主库直发 → 三库拆分后 1146：存在性回写整批
    # 失败（映射 unavailable）、存量回扫归零，过滤与回填在独立拓扑下静默失效。
    # 列序/谓词逐字照抄（调用方按下标取值）。
    "issue_vcs_index_rows": (
        "SELECT id, issue_number, vcs_exists, vcs_checked_at FROM issue WHERE repo_key=?"),
    "issue_vcs_backfill_repos": (
        "SELECT DISTINCT repo_key FROM issue "
        "WHERE vcs_checked_at IS NULL OR vcs_checked_at=''"),
    "issue_vcs_checked_count": (
        "SELECT COUNT(*) FROM issue WHERE repo_key=? AND vcs_checked_at IS NOT NULL"),
    # ── insight 数据缺失探测（observability/gap.py）跨域读口 ────────────────
    # runtime_credentials / agent_tasks 归本域；原实现在 insight 进程库直发 → 三库
    # 拆分后 1146，被 except 吞成「无静默 / 无缺失」——数据缺失探测整体失效。
    # 列序/谓词逐字照抄（调用方按下标解包）；两处 runtime_credentials 列集不同，
    # 各自保留一条（不并成超集，避免改动调用方解包顺序）。
    "runtime_credentials_gap_rows": (
        "SELECT id, device_name, name, last_seen_at, repo_key, org_id, scope"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "runtime_credentials_silent_rows": (
        "SELECT id, name, device_name, scope, owner_name, org_id, last_seen_at,"
        " status, repo_key FROM runtime_credentials WHERE status != 'revoked'"),
    # ── ACP state.db 体积治理指标（insight/observability 采样；）──
    # worker 心跳把本机 state.db 体积/清理计数写入 runtime_credentials，/metrics
    # 采样时按 host 暴露 grape_acp_state_db_bytes 等指标。
    "runtime_credentials_acp_state_rows": (
        "SELECT device_name, name, acp_state_db_bytes, acp_state_db_cleanup_counts,"
        " acp_state_db_bytes_freed_total, acp_resume_skipped_total"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    # ── 节点 /tmp 水位与 janitor 清理量（insight/observability/tmp_usage.py；）──
    # worker 最小依赖不含 prometheus_client，远端 agent 进程也没有 /metrics 端点 —— 心跳
    # 落库是唯一通路；控制面 scrape 时按 host 采样并转成 grape_node_tmp_* 序列（同 ）。
    # `tmp_percent` 是百分数（0~100），比率换算在 insight 侧做，本域只给原始列。
    # QA 第二轮 Optional：多带 `last_seen_at` 供 insight 侧做时效判定——worker 下线/
    # 失联后该行仍是 `status='active'`，若只按 host 暴露最后值，一台曾经 92% 的节点会
    # 永久触发 GrapeWorkerTmpUsageCritical（`for: 5m` 对静态值无效）。列序保持前 6 列
    # 不变（调用方按下标解包），新增会话临时根列追加在末尾。
    "runtime_credentials_tmp_rows": (
        "SELECT device_name, name, tmp_percent, tmp_janitor_removed_items_total,"
        " tmp_janitor_removed_bytes_total, last_seen_at,"
        " session_tmpdir_space_fallback_total, session_tmpdir_high_usage_total,"
        " session_tmpdir_unavailable_total"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    # ── 节点 codearts per-task 目录残留（insight/observability/codearts_tasks.py；）──
    # worker 最小依赖不含 prometheus_client且无 /metrics 端点 → 心跳落库是唯一通路；
    # 控制面 scrape 时按 host 采样转 grape_node_codearts_tasks_residual_* 序列（同 ）。
    # last_seen_at 供 insight 侧做时效判定（worker 失联后避免把最后值永久钉在 gauge 上）。
    "runtime_credentials_codearts_tasks_rows": (
        "SELECT device_name, name, codearts_tasks_residual_dirs,"
        " codearts_tasks_residual_bytes, last_seen_at"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    # ── 节点进程 orphan 巡检计数（insight/observability/proc_orphan.py；）──
    # 同 /：worker 无 /metrics 端点 → 心跳落库是唯一通路；控制面 scrape 时按
    # host 采样转 grape_node_proc_orphan_* 序列。last_seen_at 供 insight 侧做时效判定。
    "runtime_credentials_proc_orphan_rows": (
        "SELECT device_name, name, proc_orphan_removed_total, proc_orphan_kept_total,"
        " proc_orphan_escalated_total, proc_orphan_failed_total, last_seen_at"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    # ── 节点 legacy_env 通道 401/403 累计量（insight/observability/vcs_token_legacy.py；
    # R5）── worker 无 /metrics → 心跳落库是唯一通路；控制面 scrape 时按 host
    # 采样转 grape_node_vcs_legacy_auth_failures_total{host,status} 序列（同 /）。
    # last_seen_at 供 insight 侧做时效判定（worker 失联后避免把最后值永久钉在 gauge 上）。
    "runtime_credentials_vcs_legacy_auth_rows": (
        "SELECT device_name, name, vcs_legacy_auth_failures_401,"
        " vcs_legacy_auth_failures_403, last_seen_at"
        " FROM runtime_credentials WHERE status != 'revoked'"),
    "agent_task_activity_rows": (
        "SELECT repo_key, created_at, started_at, completed_at FROM agent_tasks"
        " WHERE repo_key IS NOT NULL AND repo_key != ''"),
    # ── 全局搜索（insight/routes/search.py 跨域收口）────────────────────────
    # events / agent_type 归本域；原实现取 insight 路由文件里的进程主库游标直发 →
    # 三库拆分后 1146，被两条 `except` 吞成空列表，搜索结果「事件/智能体」静默恒空。
    # 列序/谓词逐字照抄；两条都**不按仓库过滤**、也不过滤 `enable`：
    # 原 SQL 的 LIMIT 10 先于调用方 Python 侧的「可见仓库」过滤生效，把仓库条件
    # 下推到 SQL 会改变结果集（多取被过滤掉的行），故过滤与权限判定仍留调用方。
    "events_search_global": (
        "SELECT seq, repo_key, event_type, title, status FROM events"
        " WHERE LOWER(title) LIKE ? OR LOWER(event_type) LIKE ? OR LOWER(repo_key) LIKE ?"
        " ORDER BY seq DESC LIMIT 10"),
    "agent_type_search_global": (
        "SELECT agent_type, display_name, icon FROM agent_type"
        " WHERE LOWER(agent_type) LIKE ? OR LOWER(display_name) LIKE ?"),
    "runtime_credentials_619821": (
        "SELECT rc.id, rc.device_name, rc.cpu_percent, rc.memory_percent, rc.disk_percent,"
        " rc.bandwidth_percent, COALESCE(hs.health_score, 0), rc.status, rc.last_seen_at"
        " FROM runtime_credentials rc"
        " LEFT JOIN runtime_health_scores hs ON hs.runtime_id = rc.id"
        " WHERE rc.status != 'revoked'"),
    # ── QA 结论门禁读口（api/qa_gate.py）─────────────────────────────────────
    # 原实现在 api 进程主库上拼 `{structured_col}` 与场景谓词后直发 events；三库拆分后
    # api 库没有 events（视图 0 → 1146），`latest_qa_event` 恒 None → 门禁整体 fail-open
    # 失效（qa 失败也能关闭/合入）。两个动态维度（列集 / 场景回退）各登记一条语句，
    # 调用方不再拼 SQL；列序与原查询逐字一致（调用方按下标解包）。
    # 扩展列 exit_code/duration/failure_info，供 infra 中断归一化
    # 区分真实审查失败；*_full 为优先语句，缺列时按 mid/structured/text 逐级回退。
    "qa_gate_latest_event_by_scene_full": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration,"
        " failure_info, payload FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_by_scene_mid": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration"
        " FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_by_scene": (
        "SELECT seq, status, result, summary, structured_output FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_by_scene_text": (
        "SELECT seq, status, result, summary FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND scene_id=? ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene_full": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration,"
        " failure_info, payload FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    # 缺 failure_info 但仍有 structured_output/exit_code/duration 的 7 列中间回退。
    "qa_gate_latest_event_default_scene_mid": (
        "SELECT seq, status, result, summary, structured_output, exit_code, duration"
        " FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene": (
        "SELECT seq, status, result, summary, structured_output FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    "qa_gate_latest_event_default_scene_text": (
        "SELECT seq, status, result, summary FROM events "
        "WHERE repo_key=? AND issue_id IN (?, ?) AND agent_type='qa' "
        "AND (scene_id=? OR scene_id='' OR scene_id IS NULL) "
        "ORDER BY seq DESC LIMIT 1"),
    # 关联 PR 反查：payload 原值返回（JSON 解析与编号提取口径仍在调用方）。
    "qa_gate_latest_pr_payload": (
        "SELECT payload FROM events WHERE repo_key=? AND issue_id IN (?, ?) "
        "AND event_type IN ('note_hook_pr','pull_request_opened',"
        "'pull_request_updated','pull_request_merged') "
        "ORDER BY seq DESC LIMIT 1"),
    "takeover_session_status_by_task": (
        "SELECT status FROM takeover_sessions WHERE task_id=? "
        "ORDER BY created_at DESC LIMIT 1"),
    "takeover_finish_requested_by_task": (
        "SELECT finish_requested_at FROM takeover_sessions WHERE task_id=? "
        "ORDER BY created_at DESC LIMIT 1"),
    # 接管会话心跳（src/domains/mgmt/routes/takeover.py 的 progress 端点）：
    # 列名与 WHERE 逐字照抄原直发句，只按主键覆写 updated_at。
    "takeover_touch_updated_at": (
        "UPDATE takeover_sessions SET updated_at=? WHERE id=?"),
    # ── 归属回填（）──────────────────────────────────────────────
    # `issue.user_id` 在归因 miss 时落 0；该登录名后续解析成功时由 mgmt 台账
    # （`grape_t_user_attribution_pending`）驱动 `backfill_issue_user_id_by_login` 回填。
    # 谓词用「NULL / 空串 / '0' 哨兵」三种字符串比较，**不用 `user_id=0`**：MySQL 对
    # VARCHAR 列与整数比较会隐式转数字，任何非数字 user_id 都会命中（把真实归属写成 0）。
    "issue_unattributed_by_login": (
        "SELECT id FROM issue "
        "WHERE repo_key=? AND (user_id IS NULL OR user_id='' OR user_id='0') "
        "AND (LOWER(assignee)=LOWER(?) OR LOWER(created_by)=LOWER(?)) "
        "ORDER BY id LIMIT ?"),
}


@contextmanager
def _any_cursor(write: bool = False):
    """runtime 基表游标：统一走内核唯一路由判定（`db_registry.cursor_for("runtime")`）。

    Issue #4375：原实现自带第二套判定（`uses_own_dsn("runtime") ? 域连接 : 进程主库`）。
    三库拓扑下缺 `GRAPE_DSN_RUNTIME` 时它会**静默回落 mgmt 主库**，跨域读落到另一张库的
    同名表/空壳上（`Table 'grape_prod_mgmt.events' doesn't exist` 1146 的残留口子），
    与「数据本就不存在」不可区分。现在交给 `route_of`：`domain` → 域连接；`local`
    （单库拓扑 / 本域进程）→ 进程主库；三库缺 DSN → 显式 `DomainUnavailable`，绝不回落。

    `write=True` 时在回落路径提交（自有 DSN 连接本身是 autocommit，无需提交）。
    """
    if write:
        with db_registry.cursor_for("runtime", write=True) as c:
            yield c
        return
    if db_registry.db_lock_held():
        with db_registry.cursor_for("runtime") as c:
            yield c
        return
    with db_registry.read_cursor_for("runtime") as c:
        yield c


@contextmanager
def _owner_cursor(cursor: Any = None):
    """能效看板取数游标：单库/测试拓扑复用调用方游标，自有 DSN 时忽略它。

    能效看板模块（insight/observability/efficiency）的设计契约是「喂一个 cursor +
    SQLite 建表即可单测」。单库拓扑下调用方游标与进程主库本就是同一个库，复用它省
    一次嵌套加锁并保住调用方的事务快照；三库拓扑（本域有自有 DSN）下调用方游标指向
    insight 进程库（没有本域表），必须忽略 —— 那正是原来 1146 的来源。
    """
    if cursor is not None and not db_registry.uses_own_dsn("runtime"):
        yield cursor
        return
    with _any_cursor() as c:
        yield c


# MySQL 固定计划兜底。SQL 已改写为与联合索引列序一致的复合游标，
# 优化器正常即选中该索引；`FORCE INDEX` 只防「数据分布/统计信息漂移时优化器又翻回
# PRIMARY 区间扫描」这一退化（100s/轮的原始形态）。SQLite 无 index hint 语法，
# 故仅在 MySQL 方言注入——注入点集中在 _any_sql，读路径/EXPLAIN 采样共用同一文本。
_MYSQL_INDEX_HINTS = {
    "tasks_completed_page_cutoff": "idx_tasks_status_completed_id",
    "tasks_probe_completed_cutoff": "idx_tasks_status_completed_id",
}


def _any_sql(name: str) -> str:
    """取具名查询 SQL；未登记抛 KeyError（不静默退回任意 SQL）。

    MySQL 方言下对登记了 _MYSQL_INDEX_HINTS 的语句注入 `FORCE INDEX`（见该常量的
    注释）；SQLite 返回登记的原文。调用方（read_one_any / tasks_completed_page /
    named_query_sql / explain_named_query）因此看到的生产语句与采样语句始终同源。
    """
    sql = _ANY_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown portable query: {name}")
    hint = _MYSQL_INDEX_HINTS.get(name)
    if hint:
        from src.kernel.session_manager import _is_mysql_backend
        if _is_mysql_backend():
            sql = sql.replace("FROM agent_tasks ",
                              f"FROM agent_tasks FORCE INDEX ({hint}) ", 1)
    return sql


def read_one_any(name: str, params: tuple = ()) -> Any | None:
    """按具名查询读单行（任意拓扑，可移植方言）。"""
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return c.fetchone()


def read_all_any(name: str, params: tuple = ()) -> list[Any]:
    """按具名查询读多行（任意拓扑，可移植方言）。"""
    with _any_cursor() as c:
        c.execute(_any_sql(name), params)
        return list(c.fetchall() or [])

def named_query_sql(name: str) -> str:
    """具名查询的原始 SQL 文本（Issue #3813 采样日志用：打印脱敏形状的事实源）。

    只读、不执行；与 explain_named_query 共用 _any_sql 的 KeyError 口径。
    """
    return _any_sql(name)


def explain_named_query(name: str, params: tuple = ()) -> list[tuple]:
    """具名查询的执行计划（Issue #3813 slow scan 采样专用，只读不写）。

    方言：SQLite 走 ``EXPLAIN QUERY PLAN``（列形状 id/parent/notused/detail），
    MySQL 走 ``EXPLAIN``（多列，含 type/key/rows/Extra）——统一整行 tuple 返回，
    由调用方做摘要与限长（本原语不裁剪、不解释，保持 DB 事实原样）。
    未登记的具名查询抛 KeyError（与 read_*_any 同口径，不静默兜底）。
    """
    sql = _any_sql(name)
    from src.kernel.session_manager import _is_mysql_backend
    verb = "EXPLAIN" if _is_mysql_backend() else "EXPLAIN QUERY PLAN"
    with _any_cursor() as c:
        c.execute(f"{verb} {sql}", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def patrol_dispatch_stall_threshold_seconds() -> int:
    """派发静默窗默认值的单一来源（Issue #2327）。

    复用平台既有 queued 老化窗 `engine/service._STALE_QUEUED_THRESHOLD`
    （env `HEALTH_STALE_QUEUED_THRESHOLD`，默认 120s，Issue #134）——
    该常量已定义「queued 任务超龄即视为卡住」的项目口径，巡检的
    dispatch_stalled 静默窗与它同语义，故不再另立魔数。
    """
    from src.domains.runtime.engine.service import _STALE_QUEUED_THRESHOLD
    return int(_STALE_QUEUED_THRESHOLD)


def exec_any(name: str, params: tuple = ()) -> int:
    """按具名查询执行写语句（任意拓扑），返回影响行数。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(_any_sql(name), params)
        return int(getattr(cur, "rowcount", 0) or 0)


# ── QA 结论门禁（api/qa_gate.py）读口 ──────────────────────────────────────
# 只做「取数 + 旧库列回退」，事件语义（seq 最大、结论文本判定、fail-open）仍留调用方。

def qa_gate_latest_event_any(repo_key: str, issue_tags, scene_id: str,
                            default_scene: bool = False) -> tuple[Any, ...] | None:
    """该 Issue 同一流水线最新一条 qa 事件元组，无记录/异常回 None。

    首选列序（9 列）：``seq, status, result, summary, structured_output,
    exit_code, duration, failure_info, payload``（Issue #6133 补结构化证据，
    Issue #6585 追加 payload 供合入门禁取被审 head）。
    ``default_scene=True`` 用于仓库默认/未绑定场景：scene_id 为空串或 NULL 的历史
    事件同样命中（判定口径属调用方的流水线解析，本函数只按布尔选择语句）。
    旧库缺列时逐级回退：先 7 列（缺 failure_info，保留 structured/exit/duration），
    再 5 列（无 exit/duration/failure_info），最后 4 列（无 structured_output），
    调用方按元组长度兜底。
    """
    _base = ("qa_gate_latest_event_default_scene" if default_scene
             else "qa_gate_latest_event_by_scene")
    _params = (repo_key, issue_tags[0], issue_tags[1], scene_id)
    for _name in (_base + "_full", _base + "_mid", _base):
        try:
            _row = read_one_any(_name, _params)
            return tuple(_row) if _row is not None else None
        except Exception as _e:
            log.debug(f"qa gate: query {_name} unavailable, fallback: {_e}")
    _row = read_one_any(_base + "_text", _params)
    return tuple(_row) if _row is not None else None


def qa_gate_latest_pr_payload_any(repo_key: str, issue_tags) -> Any | None:
    """该 Issue 最近一条 PR 类事件的 payload 原值（不解析 JSON）；无记录回 None。"""
    _row = read_one_any("qa_gate_latest_pr_payload",
                        (repo_key, issue_tags[0], issue_tags[1]))
    return _row[0] if _row else None


# ── 接管会话状态（api/git_repo_api.py 的 tko_ 二次校验）──
# 原实现拿接管模块自己的 `db_lock` + `db.cursor()` 直查本域表：单库拓扑下就是进程
# 主库，三库拆分后 api 进程库没有该表（视图 0 → 1146），校验落到 `except → 503`
# 把**所有**接管态仓库操作打成 503。下面这条只按 task_id 取最近一条会话的 status；
# 「active 才放行」的状态机判定与 403/503 文案仍留调用方。

def takeover_finish_requested_any(task_id: str) -> bool:
    """该任务最近一条接管会话是否已申请 finish（>0 表示等待用户确认，写操作应冻结）。"""
    _task = "" if task_id is None else str(task_id)
    _row = read_one_any("takeover_finish_requested_by_task", (_task,))
    return bool(_row and int(_row[0] or 0) > 0)


def takeover_session_status_any(task_id: str) -> str | None:
    """该任务最近一条接管会话的状态（任意拓扑）；无行回 None。

    列序与原语句逐字一致（只取 ``status``），按 ``created_at DESC`` 取第一条；
    不过滤 ``status`` 也不按 token 归属过滤 —— 原实现的判定口径就这样，本函数只换通道。
    """
    _task = "" if task_id is None else str(task_id)
    _row = read_one_any("takeover_session_status_by_task", (_task,))
    return _row[0] if _row else None


# ── 接管会话心跳（src/domains/mgmt/routes/takeover.py 的 progress 端点）──
# 原实现在 mgmt 路由里拿接管引擎的 `svc.db_lock` + `svc.db.cursor()` 直发本域表：
# 单库拓扑下那是进程主库（能写通），三库拆分后 mgmt 进程库没有本表（视图 0 → 1146），
# 心跳被 `except → log.warning` 吞掉，面板「最后活动」恒停在 progress 之外的时间点。
# 语句上移本域后两条拓扑跑同一份 SQL，路由只留「失败不阻断进展上报」的业务判断。

def takeover_touch_updated_at_any(session_id: str, updated_at: str) -> int:
    """按会话 id 覆写 ``updated_at``（心跳），返回影响行数（0 = 该行不存在）。

    语义逐字照抄原直发句：
      - ``updated_at`` 写调用方算好的时间串（**不改成 NOW()**：两条后端口径一致）；
      - ``WHERE id=?`` 只命中一行，不改状态 / ``active_key`` / 其它列，无行时返回 0
        （不插入、不兜底造行）；
      - 不做 ``is_active`` 之类的业务过滤 —— 已结束会话的心跳同样落库，与原实现一致。
    通道见 ``_any_cursor(write=True)``：自有 DSN → 本域连接（autocommit，立即生效）；
    单库 / 测试 → 进程主库 + 本域 ``db_lock`` 并提交，等价于调用方原来的
    ``with db_lock: ...; db.commit()``。提交责任在本函数内闭合，因为原调用点也是
    独立于进展写回的一次提交（两段事务，不合并）。
    """
    _sid = "" if session_id is None else str(session_id)
    _ts = "" if updated_at is None else str(updated_at)
    with _any_cursor(write=True) as c:
        cur = c.execute(_any_sql("takeover_touch_updated_at"), (_ts, _sid))
        return int(getattr(cur, "rowcount", 0) or 0)


# ── insight 数据缺失探测（observability/gap.py）的基集读口 ──
# 原实现用 insight 进程库游标直查本域两张表：三库拆分后 1146 → 调用方 except 把
# 异常吞成空列表，探测恒报「无静默」。三个函数只回元组原值，静默判定/退役窗口/
# 事件生命周期仍留调用方（那是 insight 的口径，不属于本域）。

def runtime_credentials_gap_rows_any() -> list[tuple]:
    """未注销凭据的静默探测基集（7 列，列序与 insight 原 SQL 逐字一致）。"""
    return [tuple(r) for r in read_all_any("runtime_credentials_gap_rows")]


def runtime_credentials_silent_rows_any() -> list[tuple]:
    """未注销凭据的 L2 静默名单基集（9 列，含 status / owner_name / scope）。"""
    return [tuple(r) for r in read_all_any("runtime_credentials_silent_rows")]


def agent_task_activity_rows_any() -> list[tuple]:
    """有仓库归属的任务活动行 `(repo_key, created_at, started_at, completed_at)`。"""
    return [tuple(r) for r in read_all_any("agent_task_activity_rows")]


# ── 免鉴权健康端点的运行时就绪快照（insight/routes/health.py）──
# 原实现两条语句跑在**同一个**进程主库游标上（先取旗舰在线行、再取总数），且在 lib
# 可用分支上把已 materialize 的行元组又 `.fetchone()` 了一次 —— 三库拓扑下必
# AttributeError，被 `except: pass` 吞成 `agent_runtime="unknown"`。本函数用一条
# `_any_cursor()` 保留「同游标两查」的顺序语义（两次连接会看到不同快照），
# 并把 SQL 收在本域；`online/missing/unhealthy` 的命名是端点的展示口径，留调用方。

def agent_runtime_health_snapshot_any() -> tuple[Any | None, int]:
    """运行时健康快照：`(在线且健康的旗舰引擎行, runtime 总行数)`。

    旗舰行是 `(name, status, healthy)` 三列元组（列序同原 SQL），无则 `None`；
    按 `opencode → codearts → 其他` 的引擎优先级取第一行（同原 SQL 的 CASE 排序）。
    第二查只在没有旗舰行时才有意义，但为保持与原实现的语句序一致仍然执行。
    返回整行而非布尔：`online/missing/unhealthy` 的状态命名属端点展示口径，留调用方。
    """
    with _any_cursor() as c:
        c.execute(_any_sql("agent_runtimes_34b97d"))
        ready_row = c.fetchone()
        c.execute(_any_sql("agent_runtimes_total_count"))
        count_row = c.fetchone()
    total = int(count_row[0] or 0) if count_row else 0
    return (ready_row, total)


# ── 设备资源曲线采样基集（insight/observability/rollup.py）──
# 原实现「lib 可用 → lib；否则 → 进程主库兜底 SQL」；三库拓扑下 insight 进程库没有
# 本域两张表（视图 0）→ 1146，被同一函数的外层 except 吞成 `{"inserted": 0}`，
# 资源曲线整条为空且无日志指向根因。本原语把 SQL 收在本域，两条拓扑同一份语句。

def runtime_credential_sample_rows_any() -> list[tuple]:
    """未注销凭据的资源采样基集（9 列，列序与 insight 原 SQL 逐字一致）。

    列为 `(id, device_name, cpu_percent, memory_percent, disk_percent,
    bandwidth_percent, health_score, status, last_seen_at)`；`health_score` 由
    LEFT JOIN 取得、缺行时 `COALESCE` 成 0（同原 SQL）。在线判定、空值兜底与
    采样落库都是 insight 的口径，留调用方。
    """
    return [tuple(r) for r in read_all_any("runtime_credentials_619821")]


# ── 飞书扫码 onboarding：换绑清理的三个读写原语（mgmt/routes/feishu_onboard.py）──
# 三张表（chat_conversations / vod_conversations / devops_agent_session）全归本域。
# 原调用点「lib 可用 → lib；否则 → 进程主库兜底 SQL」，本批把兜底侧收成任意拓扑原语：
# 自有 DSN 走 db_registry，单库/测试拓扑回落进程库（`_any_cursor` 自带 db_lock，故调用方
# 不再自己持锁 —— 避免与测试里 monkeypatch 的裸 Lock 嵌套自死锁）。

def vod_session_id_by_repo_any(repo_key: str) -> str:
    """某仓库的 vod agent 会话 id（无则空串）；谓词与列同 mgmt 侧原查询。"""
    if not repo_key:
        return ""
    row = read_one_any("devops_session_vod_id", (str(repo_key),))
    return str(row[0] or "") if row else ""


def chat_conversations_delete_by_im_channel_any(im_channel_id: str) -> int:
    """按 IM 渠道清空 chat 会话（换绑/解绑清理），返回删除行数；空渠道名零 SQL。"""
    if not im_channel_id:
        return 0
    return exec_any("conversation_delete_by_im_channel", (str(im_channel_id),))


def vod_conversation_delete_by_session_any(agent_session_id: str) -> int:
    """按 agent_session_id 删 VOD 会话，返回删除行数；空 id 零 SQL。"""
    if not agent_session_id:
        return 0
    return exec_any("vod_conversation_delete_by_session", (str(agent_session_id),))


def vod_agent_session_ensure_any(session_id: str, repo_key: str, status: str = "idle") -> int:
    """幂等建 vod agent 会话行（已存在则不动），返回 1=新建 / 0=已存在。

    与 lib 侧 `ensure_agent_session` 同语义（INSERT IGNORE）：换绑流程可重试，
    两拓扑不会一边幂等、一边抛 (repo_key, agent_type) 唯一键冲突。
    """
    if not session_id or not repo_key:
        return 0
    return exec_any("devops_agent_session_insert_vod",
                    (str(session_id), str(repo_key), status))


# ── 存量场景绑定修复（；api 一次性迁移）──────────────────────
# 原实现从 api 进程主库直发 issue 的两条 SQL；三库拆分后 api 进程库没有 issue
# （视图 0）→ 扫描/改绑全被 except 吞成「0 修复」。issue 是本域表，SQL 只留这里。

def issue_bound_scene_rows_any() -> list[tuple]:
    """所有已绑定场景的 issue (id, repo_key, issue_number, scene_id)；空串绑定不计。"""
    return [tuple(r) for r in read_all_any("issue_bound_scene_rows", ())]


def set_issue_scene_cas_any(issue_id, old_scene: str, new_scene: str) -> int:
    """仅当 scene_id 仍是旧值时才改绑（CAS），返回影响行数；并发已改走返回 0。"""
    return exec_any("issue_scene_set_cas", (new_scene, issue_id, old_scene))


def clear_issue_conversation_ref_any(conv_id: str) -> int:
    """清空指向会话的 issue.conversation_id（任务结果按该键回写），返回影响行数。

    异常向上传播：调用方决定失败语义，不在本原语内静默吞掉悬空引用。
    """
    if not conv_id:
        return 0
    return exec_any("issue_clear_conversation_ref", (str(conv_id),))


# ── VCS 编号索引的存在性台账读写（api/issue_vcs_index.py）──────────
# 原实现从 api 进程主库直发 issue 的四条 SQL；三库拆分后 api 进程库没有 issue
# （视图 0）→ 读 1146 被吞成「回写失败 → unavailable」、回扫 1146 被吞成「0 仓」，
# VCS 存在性过滤与存量回填在独立拓扑下整体失效（卡片永不标删、过滤永不生效）。
# issue 是本域表，SQL 只留这里。
#
# `{ph}` 是 IN 列表占位符标记（按 id 个数生成 `?,?,...`）：语句文本固定在本模块，
# 调用方只能传 id 值列表 —— 参数化，不接受拼接 SQL，也不接受表名/列名入参。
# 读语句已登记在上方 `_ANY_QUERIES`（`read_one_any`/`read_all_any` 执行）。

# 时间列沿用 datetime('now')（mysql_compat 翻译成 CAST(NOW() AS CHAR)），与原实现
# 同一列同一表达式，不改「UTC 字符串」口径。
_ISSUE_VCS_QUERIES: dict[str, str] = {
    "issue_vcs_mark_deleted": (
        "UPDATE issue SET vcs_exists=0, vcs_checked_at=datetime('now') WHERE id IN ({ph})"),
    "issue_vcs_mark_restored": (
        "UPDATE issue SET vcs_exists=1, vcs_checked_at=datetime('now') WHERE id IN ({ph})"),
    "issue_vcs_stamp_checked": (
        "UPDATE issue SET vcs_checked_at=datetime('now') WHERE id IN ({ph})"),
}

# IN 列表单批上限：与原实现 `_chunks(size=500)` 逐字一致（超长语句/包体保护）。
_ISSUE_VCS_ID_CHUNK = 500


def _issue_vcs_in_stmt(name: str, ids: list) -> tuple[str, tuple]:
    """把 `{ph}` 展开成 len(ids) 个占位符，返回 (SQL, 参数元组)。"""
    sql = _ISSUE_VCS_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown issue vcs query: {name}")
    return sql.replace("{ph}", ",".join("?" * len(ids))), tuple(ids)


def issue_vcs_index_rows_any(repo_key: str) -> list[tuple]:
    """repo_key 下台账卡片 `(id, issue_number, vcs_exists, vcs_checked_at)`（无排序，同原语句）。"""
    return [tuple(r) for r in read_all_any("issue_vcs_index_rows", (repo_key,))]


def issue_vcs_backfill_repo_keys_any() -> list[str]:
    """尚待校验（vcs_checked_at 为空/NULL）的仓库集合，按 DISTINCT repo_key。"""
    return [r[0] for r in read_all_any("issue_vcs_backfill_repos", ()) if r[0]]


def issue_vcs_checked_count_any(repo_key: str) -> int:
    """该仓库已写入校验时间戳的卡片数（`vcs_checked_at IS NOT NULL`，空串仍计）。"""
    row = read_one_any("issue_vcs_checked_count", (repo_key,))
    return int(row[0] or 0) if row else 0


#issue 按 id 批量取列的 IN 单批上限（SQLite 变量上限/包体保护，与既有分块查询同值）。
_ISSUE_ID_CHUNK = 500


def issue_stage_status_rows(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    """按 id 批量取 issue 的 `(id, stage, status)`，无过滤、无排序（同原 JOIN 右表取列）。

    供跨域 JOIN 拆分用（api/feedback_status.py：user_feedback ⋈ issue，右表归本域）。
    原语句对 issue 侧没有任何谓词，所以这里也不加（软删/子任务口径由调用方判定）；
    id 非法/为 None 的元素直接丢弃，空列表返回 []。分块只为占位符数量上限，
    行集合与一次 IN 等价。
    """
    want = [i for i in (ids or []) if i is not None]
    if not want:
        return []
    size = max(1, int(chunk or _ISSUE_ID_CHUNK))
    out: list[tuple] = []
    for i in range(0, len(want), size):
        part = want[i:i + size]
        ph = ",".join(["?"] * len(part))
        with _any_cursor() as c:
            c.execute(f"SELECT id, stage, status FROM issue WHERE id IN ({ph})",
                      tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


# ── 跨域 JOIN 拆分的右表读口（agent_tasks / runtime_credentials 归本域）──────
# 调用方是 insight 的 token 三级归因（observability/tokens.py）：原实现一条
# `obs_llm_usage LEFT JOIN agent_tasks t ON t.id = u.task_id`，外加一条
# `SELECT id, COALESCE(NULLIF(device_name,''), name, '') FROM runtime_credentials WHERE id IN (...)`。
# 两张表都归本域，三库独立后 insight 进程库里没有它们（视图 0）→ 1146 被调用方
# except 吞成「空窗口 / 无显示名」。语句文本固定在本模块（`{ph}` 只按 id 个数展开），
# 调用方只能传 id 值列表，不接受拼接 SQL / 表名 / 列名。

_TASK_SIDE_QUERIES: dict[str, str] = {
    "task_issue_ids": "SELECT id, issue_id FROM agent_tasks WHERE id IN ({ph})",
    "runtime_credential_display_names": (
        "SELECT id, COALESCE(NULLIF(device_name,''), name, '') FROM runtime_credentials "
        "WHERE id IN ({ph})"),
}


def _task_side_in_stmt(name: str, ids: list) -> tuple[str, tuple]:
    """把 `{ph}` 展开成 len(ids) 个占位符，返回 (SQL, 参数元组)。"""
    sql = _TASK_SIDE_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown task side query: {name}")
    return sql.replace("{ph}", ",".join("?" * len(ids))), tuple(ids)


def _task_side_in_rows(name: str, ids, chunk: int) -> list[tuple]:
    """按 `{ph}` 模板分块读，返回行元组列表（顺序 = 表序，不排序）。"""
    want: list = []
    seen: set = set()
    for i in (ids or []):
        if i is None or str(i) == "":
            continue
        key = str(i)
        if key in seen:
            continue
        seen.add(key)
        want.append(i)
    if not want:
        return []
    size = max(1, int(chunk or _ISSUE_ID_CHUNK))
    out: list[tuple] = []
    for i in range(0, len(want), size):
        sql, args = _task_side_in_stmt(name, want[i:i + size])
        with _any_cursor() as c:
            c.execute(sql, args)
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def task_issue_id_rows(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    """按任务 id 批量取 `(task_id, issue_id)`（供跨域 JOIN 拆分，右表 = agent_tasks）。

    列序与改造前宽 SQL 的 `t.issue_id` 侧一致；无谓词、无排序。任务行不存在 → 该 id
    无行（即 LEFT JOIN 的 NULL 侧，由调用方补 None）。id 为 None/空串的元素丢弃并去重，
    空列表返回 []。分块只为占位符数量上限，行集合与一次 IN 等价。
    """
    return _task_side_in_rows("task_issue_ids", ids, chunk)


def runtime_credential_display_names(ids, chunk: int = _ISSUE_ID_CHUNK) -> list[tuple]:
    """按凭据 id 批量取 `(id, 显示名)`；显示名 = `COALESCE(NULLIF(device_name,''), name, '')`。

    表达式与改造前逐字一致：device_name 为空/NULL 时退回 name，两者都空 → 空串。
    无排序（调用方按键取值，不依赖顺序）。分块与去重口径同 `task_issue_id_rows`。
    """
    return _task_side_in_rows("runtime_credential_display_names", ids, chunk)


# ── 流水线业务状态 / 阶段任务引用读口（api/pipeline_status.py）────────────────
# 原实现三条 SQL 从 api 进程主库直发，表 `issue` / `issue_state` / `agent_tasks`
# 三张全归本域。三库独立后 api 进程库里没有它们（视图 0）→ 1146 被调用方裸
# `except` 吞成「无业务状态 / 无任务引用」：流水线页的需求级 review_status 恒空、
# 每个段的 task_ref/result_ref 恒 unavailable（Level-1 展示整体失效）。
# 语句文本固定在本模块（`{repo_ph}` / `{seq_ph}` 只按值个数展开成占位符），
# 调用方只能传 repo_key / seq 值列表，不接受拼接 SQL / 表名 / 列名。
# 列序与原 SELECT 逐字一致；`created_at` 只为本域内部排序取用，不返回调用方。
_PIPELINE_STATUS_QUERIES: dict[str, str] = {
    "pipeline_issue_stage_status": (
        "SELECT stage, status FROM issue WHERE repo_key IN ({repo_ph}) AND issue_number=?"),
    "pipeline_issue_state_stage": (
        "SELECT stage FROM issue_state WHERE repo_key IN ({repo_ph}) AND issue_id=?"),
    "pipeline_segment_task_rows": (
        "SELECT id, event_seq, status, result_text, exit_code, errors, created_at "
        "FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL "
        "ORDER BY created_at ASC, id ASC"),
    "pipeline_segment_task_rows_by_seq": (
        "SELECT id, event_seq, status, result_text, exit_code, errors, created_at "
        "FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL AND event_seq IN ({seq_ph}) "
        "ORDER BY created_at ASC, id ASC"),
    # 流水线视图可观测性（阻塞原因/阶段链/最后有效进展/心跳）。
    # created_at 仍只用于本域排序，返回列供 api/pipeline_status 组装 observability。
    "pipeline_latest_task_progress": (
        "SELECT id, event_seq, status, errors, started_at, completed_at, runtime_id, "
        "created_at FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL "
        "ORDER BY created_at ASC, id ASC"),
    "pipeline_latest_task_progress_by_seq": (
        "SELECT id, event_seq, status, errors, started_at, completed_at, runtime_id, "
        "created_at FROM agent_tasks "
        "WHERE repo_key IN ({repo_ph}) AND event_seq IS NOT NULL AND event_seq IN ({seq_ph}) "
        "ORDER BY created_at ASC, id ASC"),
}

#repo_key 的 IN 单批上限（与既有分块查询同值；正常入参 = 一个需求的候选仓库键，远小于此）。
_PIPELINE_STATUS_CHUNK = _ISSUE_ID_CHUNK


def _pipeline_status_stmt(name: str, repo_keys: list, extra: tuple = (),
                          seqs: list | None = None) -> tuple[str, tuple]:
    """展开 `{repo_ph}` / `{seq_ph}`，返回 (SQL, 参数元组)。

    参数顺序与模板占位符顺序一致：repo_keys → seqs → 末尾固定谓词值（extra）。
    """
    sql = _PIPELINE_STATUS_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown pipeline status query: {name}")
    sql = sql.replace("{repo_ph}", ", ".join(["?"] * len(repo_keys)))
    params: list = list(repo_keys)
    if seqs is not None:
        sql = sql.replace("{seq_ph}", ", ".join(["?"] * len(seqs)))
        params.extend(seqs)
    params.extend(extra)
    return sql, tuple(params)


def _pipeline_status_rows(name: str, repo_keys: list, extra: tuple = (),
                          seqs: list | None = None,
                          chunk: int = _PIPELINE_STATUS_CHUNK) -> list[tuple]:
    """按 repo_key 分块执行（seqs 仍在单条语句内），返回合并后的行元组列表。"""
    size = max(1, int(chunk or _PIPELINE_STATUS_CHUNK))
    out: list[tuple] = []
    for i in range(0, len(repo_keys), size):
        sql, args = _pipeline_status_stmt(name, repo_keys[i:i + size], extra, seqs)
        with _any_cursor() as c:
            c.execute(sql, args)
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def _created_at_asc_key(value: Any) -> tuple:
    """`ORDER BY created_at ASC` 的 Python 等价键（NULL 在前：sqlite 与 MySQL 的 ASC 都如此）。"""
    if value is None:
        return (0, "")
    return (1, value)


def _id_asc_key(value: Any) -> tuple:
    """`ORDER BY id ASC` 的 Python 等价键（整型按数值、文本按字面，避免混型比较报错）。"""
    if isinstance(value, (int, float)):
        return (0, float(value), "")
    return (1, 0.0, str(value if value is not None else ""))


def issue_business_stage_status_any(repo_keys, issue_number) -> tuple[str, str]:
    """需求级 `(stage, status)`：issue 单表权威（列序同原语句，无排序 → 取第一行）。

    与原 `SELECT stage, status ... WHERE repo_key IN (...) AND issue_number=?` 同口径：
    不做 status/stage 过滤（软删、终态行照旧命中），NULL → 空串。空 repo_keys 零 SQL。
    候选键正常 ≤ 4 个（一个仓库的各平台别名），分块只为占位符数量上限。
    """
    keys = list(repo_keys or [])
    if not keys:
        return ("", "")
    for row in _pipeline_status_rows("pipeline_issue_stage_status", keys, (str(issue_number),)):
        return (row[0] or "", row[1] or "")
    return ("", "")


def issue_state_stage_any(repo_keys, issue_id) -> str:
    """issue_state 兜底阶段（`issue_id` 形如 `#5`，与原调用方传参逐字一致）。

    无行/NULL → 空串；空 repo_keys 零 SQL。
    """
    keys = list(repo_keys or [])
    if not keys:
        return ""
    for row in _pipeline_status_rows("pipeline_issue_state_stage", keys, (str(issue_id),)):
        return row[0] or ""
    return ""


def segment_task_rows_any(repo_keys, seqs=None) -> list[tuple]:
    """按 repo_key（可限定 event_seq）取
    `(id, event_seq, status, result_text, exit_code, errors)`。

    顺序 = 原语句 `ORDER BY created_at ASC, id ASC`：分块后按同一键重排（单块时即语句
    自身的顺序），保证调用方「同一 seq 保留最后创建的一条」的覆盖语义跨块一致。
    `seqs` 的过滤口径与原实现逐字一致：给空值/全空列表 → 不加该谓词（照旧整仓取）。
    `created_at` 只用于排序，不进入返回列。

    Issue #4902：额外返回 `exit_code`/`errors`，供读取侧 `build_task_ref`/
    `build_result_ref` 推导终态语义（completed + 非零退出不得再计为成功）。
    """
    keys = list(repo_keys or [])
    if not keys:
        return []
    want = [s for s in (seqs or []) if s]
    name = "pipeline_segment_task_rows_by_seq" if want else "pipeline_segment_task_rows"
    rows = _pipeline_status_rows(name, keys, (), want or None)
    rows.sort(key=lambda r: (_created_at_asc_key(r[6]), _id_asc_key(r[0])))
    return [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]


def latest_task_progress_rows_any(repo_keys, seqs=None) -> list[tuple]:
    """Issue #4412：取 `(id, event_seq, status, errors, started_at, completed_at,
    runtime_id)`，供流水线/详情视图组装阻塞原因与有效进展。

    排序口径同 ``segment_task_rows_any``（created_at ASC, id ASC），调用方可按
    event_seq 保留最后一条。空列表 / 无匹配返回 []，查询失败由调用方降级。
    """
    keys = list(repo_keys or [])
    if not keys:
        return []
    want = [s for s in (seqs or []) if s]
    name = "pipeline_latest_task_progress_by_seq" if want \
        else "pipeline_latest_task_progress"
    rows = _pipeline_status_rows(name, keys, (), want or None)
    rows.sort(key=lambda r: (_created_at_asc_key(r[7]), _id_asc_key(r[0])))
    return [(r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows]


# 失败留痕按 task_id 时间窗限频。pipeline_status / stall_observe 会秒级
# 重复观测同一失败，未限频时 WARNING 淹没真实告警。限频只压缩「同一 task 同一窗口」的
# 重复噪声：不同 task 仍各自留痕，成功一次即清空该 task 的节流项。
#
# 数值来源（五源闸门；登记与定案证据见 docs/issue-5271/pending-values.md）：
# 窗口 600.0：业务要求来自 「失败留痕保留 + task_id 维度限频」；窗口长度本身无
# 实测 → <undecided: 需要生产同 task 失败速率与可接受告警延迟测量来收敛>
# 上限 1024：节流表内存有界的工作值 → <undecided: 需要并发失败 task 基数与单进程
# 内存预算测量来收敛>

# 二者均可由 GRAPE_LATEST_MSG_WARN_WINDOW（秒）/ GRAPE_LATEST_MSG_WARN_MAX_KEYS 覆盖，
# 测量到位后按实测收敛默认值。
_LATEST_MSG_WARN_WINDOW_DEFAULT = 600.0  # <undecided: pending-values>
_LATEST_MSG_WARN_MAX_KEYS_DEFAULT = 1024  # <undecided: pending-values>
# 节流表必须有界的硬顶：env 给出有限但巨大的值（如 1e308）时按硬顶收敛，
# 否则「运维误配不关闭限频」会退化为近乎无界增长。
_LATEST_MSG_WARN_MAX_KEYS_CEILING = 65536
# 按 task_id 固定窗口去重复用 kernel 单源 `WindowDeduper`（窗口滚动 + reset + 有界淘汰）。
# 单例随环境覆盖的窗口/上限变化重建；`clock` 动态读 `_now`，测试可替换时钟。
_now = time.monotonic
_latest_msg_warn_deduper: WindowDeduper | None = None
_latest_msg_warn_deduper_limits: tuple[float, int] | None = None


def _positive_env(name: str, default, convert):
    """读取正数 env 覆盖；非数值/非有限/溢出/非正一律回退默认（运维误配不关闭限频）。"""
    import math
    import os as _os
    try:
        v = convert(_os.environ.get(name, ""))
        finite = math.isfinite(float(v))
    except (TypeError, ValueError, OverflowError):
        return default
    return v if finite and v > 0 else default


def _latest_msg_warn_window_s() -> float:
    return _positive_env("GRAPE_LATEST_MSG_WARN_WINDOW",
                         _LATEST_MSG_WARN_WINDOW_DEFAULT, float)


def _latest_msg_warn_max_keys() -> int:
    max_keys = _positive_env("GRAPE_LATEST_MSG_WARN_MAX_KEYS",
                             _LATEST_MSG_WARN_MAX_KEYS_DEFAULT,
                             lambda s: int(float(s)))
    return min(max_keys, _LATEST_MSG_WARN_MAX_KEYS_CEILING)


def _latest_msg_warn_deduper_for(window: float, max_keys: int) -> WindowDeduper:
    global _latest_msg_warn_deduper, _latest_msg_warn_deduper_limits
    limits = (window, max_keys)
    if _latest_msg_warn_deduper is None or _latest_msg_warn_deduper_limits != limits:
        _latest_msg_warn_deduper = WindowDeduper(
            window_seconds=window, clock=lambda: _now(), max_keys=max_keys)
        _latest_msg_warn_deduper_limits = limits
    return _latest_msg_warn_deduper


def _warn_latest_task_messages(task_id: str, exc: BaseException) -> None:
    """按 task_id 限频的失败留痕（Issue #5271；异常文本保留原样便于定位）。"""
    deduper = _latest_msg_warn_deduper_for(
        _latest_msg_warn_window_s(), _latest_msg_warn_max_keys())
    if not deduper.note(task_id).emit_full:
        return
    log.warning(f"latest_task_messages: query failed task={task_id}: {exc} "
                f"{db_registry.conn_facts('runtime')}")


def _clear_latest_task_messages_warn(task_id: str) -> None:
    """读取成功后清空该 task 的告警节流项（下一次故障立即留痕）。"""
    if _latest_msg_warn_deduper is not None:
        _latest_msg_warn_deduper.reset(task_id)


def latest_task_messages(task_id, limit: int = 200) -> list[dict]:
    """Issue #4412：只读任务消息流（seq 升序；含 content 供错误流兜底观测）。

    API/可观测性读侧的 public 单源——调用方（api/pipeline_status、engine/
    stall_observe）不得再各自持有 engine 私有查询。task_id 为空 / 查询失败
    由调用方降级为 []。

    Issue #5271：失败留痕按 task_id 时间窗限频，避免秒级重复观测把同一失败刷成
    告警洪峰；读取成功即清空该 task 的节流项，恢复后的再次故障照常留痕。
    """
    if not task_id:
        return []
    # task_messages 归 runtime 域（configs/table_ownership.json）。mgmt 进程的默认库
    # 只有本域表、三库拓扑下也没有跨域视图，直接用进程库查询每轮必失败
    # （"Table 'grape_prod_mgmt.task_messages' doesn't exist" 刷 warning）。
    # 统一走仓内唯一路由原语 `_any_cursor()`（收口）：domain → 域连接，
    # local（单库/本域进程）→ 进程主库，三库缺 DSN → 显式 DomainUnavailable，
    # 绝不静默回落进程库——调用方看到的是明确的失败留痕，而不是「表为空」。
    _sql = ("SELECT type, tool, input_json, content, created_at, seq FROM task_messages "
            "WHERE task_id=? ORDER BY seq DESC LIMIT ?")
    try:
        with _any_cursor() as c:
            c.execute(_sql, (task_id, int(limit)))
            rows = c.fetchall() or []
    except Exception as exc:
        # （QA 第三轮）：查询失败需留痕——调用方（stall_observe）对 [] 只是
        # 降级，外层 try 捕获不到这里的 return，静默返回等于丢可观测性。
        _warn_latest_task_messages(task_id, exc)
        return []
    _clear_latest_task_messages_warn(task_id)
    out = [{"type": r[0], "tool": r[1], "input_json": r[2], "content": r[3],
            "created_at": r[4], "seq": r[5]} for r in rows]
    out.reverse()
    return out


def runtime_snapshot(runtime_id) -> dict:
    """Issue #4412：只读运行时健康快照（可观测性读侧 public 单源）。

    runtime_id 空 / 不存在 / 查询失败 → {}（调用方按 unknown 降级）。
    """
    if not runtime_id:
        return {}
    try:
        return get_runtime(int(runtime_id)) or {}
    except Exception:
        return {}


def apply_issue_vcs_existence_any(deleted_ids: list, restored_ids: list,
                                  stamped_ids: list) -> int:
    """原子回写 issue 台账的 VCS 存在性三态（标删/恢复/盖时间戳），返回影响行数。

    原实现把三组 UPDATE 放在一次 `db_lock` + 一次 `db.commit()` 里；这里用 `_any_tx()`
    保持同一原子性（自有 DSN 真事务 / 单库回落进程库并提交），失败整批回滚后由调用方
    映射为 unavailable。幂等：同一批 id 重跑只会重复盖同一时间戳，行数不叠加业务语义。
    """
    total = 0
    with _any_tx() as c:
        for name, ids in (("issue_vcs_mark_deleted", deleted_ids),
                          ("issue_vcs_mark_restored", restored_ids),
                          ("issue_vcs_stamp_checked", stamped_ids)):
            for start in range(0, len(ids), _ISSUE_VCS_ID_CHUNK):
                part = list(ids[start:start + _ISSUE_VCS_ID_CHUNK])
                if not part:
                    continue
                sql, params = _issue_vcs_in_stmt(name, part)
                cur = c.execute(sql, params)
                total += int(getattr(cur, "rowcount", 0) or 0)
    return total


# ── 归属回填（）──────────────────────────────────────────────────
# `issue.user_id` 在归因 miss 时落 0；该登录名后续解析成功时由 mgmt 台账
# （`grape_t_user_attribution_pending`）驱动本原语回填历史归属。写留在本域（issue 归
# runtime），调用方只传 (repo_key, login, user_id, limit) —— 三库拓扑不会 1146。
# 读候选用上方 `_ANY_QUERIES` 的 `issue_unattributed_by_login`；写语句是随批大小生成
# 占位符的单条 `UPDATE ... WHERE id IN (...)`（无法静态登记），谓词与旧逐行语句逐字一致。


def backfill_issue_user_id_by_login(repo_key: str, login: str, user_id: Any,
                                    limit: int = 100, max_pages: int = 10) -> int:
    """回填该仓库下「assignee/created_by = login 且 user_id 为空/0」的需求行归属。

    ``limit`` / ``max_pages`` 数值来源见 docs/issue-6125/pending-values.md
    （`<undecided>`：缺积压规模实测）。

    Issue #6125：归因 miss 期间建卡的 `issue` 行 user_id 落 0（个人看板与 scope=user 派发
    口径失真）。登录名后续解析成功时，mgmt 台账驱动本原语把历史行回填成权威 user_id。

    Issue #6126 范围标注：**历史数据回填属另立单**（#6126 明确不做回填）——本原语为
    #6125 既有承载，#6126 验收不覆盖回填行为；保留实现供回填专项单复用。

    - 候选锁外读（`read_all_any`），写走本域 `_any_tx`（短事务，单库拓扑才持 db_lock）；
    - 分页 ≤ `limit`（默认 100）/批，最多 `max_pages` 批，避免单仓历史行拖死事件线程；
    - 已归属行不会被覆盖（UPDATE 带同样的空/0 谓词，天然幂等）。
    返回实际回填行数。
    """
    rk = str(repo_key or "").strip()
    login_s, uid = str(login or "").strip(), str(user_id or "").strip()
    if not rk or not login_s or uid in ("", "0"):
        return 0
    size = max(1, min(int(limit or 100), 500))
    total = 0
    for _ in range(max(1, int(max_pages or 1))):
        try:
            rows = read_all_any("issue_unattributed_by_login",
                                (rk, login_s, login_s, size))
        except Exception as exc:  # noqa: BLE001 - 回填失败只留痕，不影响解析结果
            log.warning(f"attribution backfill candidates failed (repo={rk!r}, login={login_s!r}): {exc}")
            return total
        ids = [r[0] for r in (rows or []) if r and r[0] is not None]
        if not ids:
            return total
        try:
            # CS4-13：单批 UPDATE（IN 列表），不再逐行 execute —— 同批 ≤size 行，
            # 占位符按行数生成、值全部参数绑定；谓词与原逐行语句一致（只认空/0 行）。
            marks = ",".join("?" for _ in ids)
            sql = ("UPDATE issue SET user_id=? WHERE id IN (" + marks + ") "
                   "AND (user_id IS NULL OR user_id='' OR user_id='0')")
            with _any_tx() as c:
                cur = c.execute(sql, (uid, *ids))
                _changed = int(getattr(cur, "rowcount", 0) or 0)
                total += _changed
            # C3（平台复审惯例同 issue_status_failed_backfill）：批量改写需求归属是
            # 系统态写操作，必须可从审计链路回溯「何时、依据哪次解析、把哪些需求判给
            # 该用户」；审计失败显式 ERROR，不再静默降级为 warning。
            if _changed:
                try:
                    from src.domains.mgmt.public import log_audit
                    log_audit(
                        "issue_user_id_backfill",
                        user_id=uid,
                        detail={
                            "repo_key": str(rk or ""),
                            "login": str(login_s or ""),
                            "user_id": str(uid),
                            "updated": int(_changed),
                            "source": "runtime_public_backfill_issue_user_id_by_login",
                        },
                    )
                except Exception as _au:  # noqa: BLE001 - 审计失败必须可见
                    log.error(
                        f"attribution backfill audit failed (repo={rk!r}, login={login_s!r}): {_au}"
                    )
        except Exception as exc:  # noqa: BLE001
            log.warning(f"attribution backfill write failed (repo={rk!r}, login={login_s!r}): {exc}")
            return total
        if len(ids) < size:
            return total
    return total


# ── A2A 派发门禁读路径（api/a2a_dispatch_guard.py）──────────────────────────
#
# events / event_skipped 归本域。原实现从 api 进程主库直发，三库拆分后 api 进程库
# 没有这两张表（视图 0 → 1146），四条门禁查询全被内部 except 吞成空结果：
# 1) 下游 running 判定恒「无下游」→ 上游重复派发（防抖退回原状，白烧执行槽位）；
# 2) 时间窗去重恒「无重复」→ 未带 idempotency_key 的派发可双写（唯一索引只兜带键路径）；
# 3) 活跃重复判定恒「无活跃」→ 同 issue+scene+agent 并发落第二个事件；
# 4) storm 观测恒 count=1（只剩 upcoming）→ 「反复跳过」永不告警。

#
# 语句文本固定在本模块；`statuses` 只作为**值**绑定，并按白名单过滤（表名/列名
# 不入参，调用方不能传 SQL）。活跃状态集合的默认值与调用方 `_ACTIVE_STATUS` 一致。
_A2A_EVENT_STATUSES = frozenset({"queued", "dispatched", "running", "completed",
                                 "failed", "cancelled", "timeout"})

A2A_ACTIVE_STATUS = ("running", "dispatched")

# `{ph}` 是 IN 列表占位符标记（按白名单过滤后的状态个数生成 `?,?,...`）。
_A2A_EVENT_QUERIES: dict[str, str] = {
    "a2a_active_event_rows": (
        "SELECT seq, agent_type, status, created_at, scene_id FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND status IN ({ph}) ORDER BY seq DESC LIMIT ?"),
    "a2a_active_dup_rows": (
        "SELECT seq, created_at, status, scene_id, payload FROM events "
        "WHERE repo_key=? AND issue_id=? AND event_type='a2a_event' "
        "AND agent_type=? AND status IN ({ph}) ORDER BY seq DESC LIMIT ?"),
}


def _a2a_event_stmt(name: str, statuses) -> tuple[str, list[str]]:
    """展开 `{ph}`：statuses 过白名单 + 去重保序，返回 (SQL, 状态值列表)。

    白名单外的值直接丢弃（原 `IN (...)` 对未知状态本就零命中，口径不变）；
    全被过滤时调用方不发起查询（等价空结果集）。
    """
    sql = _A2A_EVENT_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown a2a event query: {name}")
    wanted: list[str] = []
    for raw in (statuses or ()):
        val = str(raw or "").strip()
        if val in _A2A_EVENT_STATUSES and val not in wanted:
            wanted.append(val)
    return sql.replace("{ph}", ",".join(["?"] * len(wanted))), wanted


def a2a_active_event_rows(repo_key: str, issue_id: str,
                          statuses=A2A_ACTIVE_STATUS,
                          limit: int = 50) -> list[tuple]:
    """同 Issue 的 a2a_event 按状态集合取 `(seq, agent_type, status, created_at, scene_id)`。

    无状态可查（statuses 全不在白名单）返回 []，不发起查询。
    """
    sql, wanted = _a2a_event_stmt("a2a_active_event_rows", statuses)
    if not wanted:
        return []
    with _any_cursor() as c:
        c.execute(sql, (repo_key, issue_id, *wanted, max(1, int(limit or 50))))
        return [tuple(r) for r in (c.fetchall() or [])]


def a2a_active_dup_rows(repo_key: str, issue_id: str, agent_type: str,
                        statuses=A2A_ACTIVE_STATUS,
                        limit: int = 20) -> list[tuple]:
    """同 Issue + 同目标 agent 的活跃 a2a_event 取
    `(seq, created_at, status, scene_id, payload)`（最近 limit 条）。"""
    sql, wanted = _a2a_event_stmt("a2a_active_dup_rows", statuses)
    if not wanted:
        return []
    with _any_cursor() as c:
        c.execute(sql, (repo_key, issue_id, agent_type, *wanted,
                        max(1, int(limit or 20))))
        return [tuple(r) for r in (c.fetchall() or [])]


def a2a_window_dedup_rows(repo_key: str, issue_id: str, agent_type: str) -> list[tuple]:
    """时间窗去重候选：同 Issue + 同目标 agent 最近 20 条
    `(seq, created_at, status, scene_id, idempotency_key, payload, result, summary)`
    （状态/时间窗/轮次判定留在调用方）。"""
    return [tuple(r) for r in read_all_any(
        "a2a_window_dedup_rows", (repo_key, issue_id, agent_type))]


def a2a_previous_event_row(repo_key: str, issue_id: str, agent_type: str,
                           before_seq: int) -> tuple | None:
    """同 Issue + 同目标 agent 严格早于 before_seq 的最近 a2a_event
    `(seq, payload)`；无更早事件返回 None。"""
    row = read_one_any(
        "a2a_previous_event_row",
        (repo_key, issue_id, agent_type, int(before_seq or 0)))
    return tuple(row) if row else None


def a2a_storm_event_times(repo_key: str, issue_id: str, agent_type: str) -> list[tuple]:
    """storm 观测：同 Issue + 同目标 agent 最近 50 条 a2a_event 的 `(created_at,)`。"""
    return [tuple(r) for r in read_all_any(
        "a2a_storm_event_times", (repo_key, issue_id, agent_type))]


def a2a_storm_skip_rows(repo_key: str, issue_id: str) -> list[tuple]:
    """storm 观测：同 Issue 最近 100 条 event_skipped 的 `(created_at, detail)`。"""
    return [tuple(r) for r in read_all_any(
        "a2a_storm_skip_rows", (repo_key, issue_id))]


# ── autopilot 执行记录 / 引擎实例校验 / 技能名（mgmt/routes/autopilot.py 收口）──
#
# 这些站点原来是「lib 优先 + 本地 SQL 兜底」：兜底 SQL 留在 mgmt 文件里 → 静态面恒计
# 跨域引用；三库拓扑下 mgmt 进程库没有这些表（视图 0 → 1146，被内部 except 吞成
# 空结果/假 0），是「静默数据分裂」的典型来源。现按表上移成运行域原语。

_RUNTIME_ID_CHUNK = 400


def runtimes_credential_ids_any(ids) -> dict[int, int]:
    """按引擎实例 id 批量取 (id → credential_id)（任意拓扑）。

    原语句 `SELECT id, credential_id FROM agent_runtimes WHERE id IN (...)`；参数超过
    400 个时按 400 分块（避免撞绑定参数上限），块间无顺序依赖、结果合并即可。
    """
    vals = [int(x) for x in (ids or [])]
    out: dict[int, int] = {}
    for start in range(0, len(vals), _RUNTIME_ID_CHUNK):
        chunk = vals[start:start + _RUNTIME_ID_CHUNK]
        ph = ", ".join(["?"] * len(chunk))
        with _any_cursor() as c:
            c.execute(f"SELECT id, credential_id FROM agent_runtimes WHERE id IN ({ph})",
                      tuple(chunk))
            for r in (c.fetchall() or []):
                out[int(r[0])] = int(r[1] or 0)
    return out


# 覆盖矩阵引擎行（含 installed_plugins 自报探测）——语句固定在本域，
# insight 侧只传凭据 id 列表，不接受拼接 SQL。
_PLUGIN_COVERAGE_ENGINE_COLS = (
    "id, name, display_name, status, healthy, last_seen_at")


def plugin_coverage_engine_rows_any(cred_ids) -> list[tuple]:
    """覆盖矩阵的引擎行（任意拓扑），按 id 升序。

    行形 ``[(id, name, display_name, status, healthy, last_seen_at, self_report_json)]``；
    只取 ``installed=1`` 且 ``credential_id IN (...)``（矩阵列 = 已安装引擎，Spec 风险
    缓解：N×M 控制在列侧）。``agent_runtimes.installed_plugins`` 列缺失（B5 #1088 契约
    未落库，当前 DDL 即无该列）→ 第 7 项恒 ``None``，调用方按「引擎未自报」处理
    （presence=missing），与 ``plugin_state._read_self_report_plugins`` 缺列降级同口径。
    凭据 id 超过 400 个按块分批；块间按 id 去重排序（结果与单条 SQL 等价）。
    """
    vals = [int(x) for x in (cred_ids or []) if x]
    if not vals:
        return []
    rows: dict[int, tuple] = {}
    for start in range(0, len(vals), _RUNTIME_ID_CHUNK):
        chunk = vals[start:start + _RUNTIME_ID_CHUNK]
        ph = ", ".join(["?"] * len(chunk))
        with _any_cursor() as c:
            try:
                has_col = _table_has_column(c, "agent_runtimes", "installed_plugins")
            except Exception as e:
                log.debug(f"agent_runtimes column probe skipped (plugin coverage): {e}")
                has_col = False
            cols = _PLUGIN_COVERAGE_ENGINE_COLS + (", installed_plugins" if has_col else "")
            c.execute(f"SELECT {cols} FROM agent_runtimes"
                      f" WHERE installed=1 AND credential_id IN ({ph})",
                      tuple(chunk))
            for r in (c.fetchall() or []):
                rows[int(r[0])] = tuple(r) if has_col else tuple(r) + (None,)
    return [rows[k] for k in sorted(rows)]


def delete_autopilot_executions_by_task_any(task_id) -> int:
    """删除某巡检任务的执行记录（任意拓扑），返回删除行数。"""
    return exec_any("autopilot_executions_delete_by_task", (int(task_id),))


def set_autopilot_findings_any(exec_id, findings_json: str) -> int:
    """回写某次巡检的 findings_json（任意拓扑），返回影响行数。"""
    return exec_any("autopilot_findings_set", (findings_json, int(exec_id)))


def autopilot_execution_findings_result_any(exec_id) -> tuple | None:
    """取执行记录的 (findings_json, result)（任意拓扑）；不存在返回 None。"""
    return read_one_any("autopilot_execution_findings_result", (int(exec_id),))


def autopilot_execution_detail_any(exec_id) -> tuple | None:
    """取执行记录的 (task_id, findings_json, result, status)（任意拓扑）；无行返回 None。"""
    return read_one_any("autopilot_execution_detail", (int(exec_id),))


def skill_display_name_official_any(skill_name: str) -> str:
    """按技能名取官方启用技能的 display_name（任意拓扑）；无该技能/空名返回空串。

    原语句的两处过滤（`is_active=1` / `scope='official'`）照抄：下架技能与非官方技能
    同样取不到显示名，前端回退 Skill ID 的口径不变。
    """
    if not skill_name:
        return ""
    row = read_one_any("skill_display_name_official", (skill_name,))
    return str(row[0] or "") if row else ""


def skill_display_name_by_id_any(skill_id) -> str | None:
    """按技能 id 取 active 技能的 display_name（任意拓扑）。

    返回 None 表示**无 active 行**（回退链继续往下走）；返回 "" 表示有行但
    display_name 为空（调用方回退 skill_name）。两者语义不同，不能都压成空串，
    否则失活/不存在的 id 会让回退链提前终止在 skill_name 上。
    """
    row = read_one_any("skill_display_name_by_id", (int(skill_id),))
    return None if row is None else str(row[0] or "")


def skill_display_name_by_scope_any(skill_name: str, scope: str, owner_id: str) -> str | None:
    """按 (skill_name, scope, owner_id) 取 active 技能的 display_name（任意拓扑）。

    None/"" 的区分同 `skill_display_name_by_id_any`。原实现把 user / repo 两档写成
    两条字面量 SQL（`scope='user'` / `scope='repo'`），档位只是谓词值，合并成一条
    参数化语句后由调用方传 `scope`。
    """
    row = read_one_any("skill_display_name_by_scope", (skill_name, scope, owner_id))
    return None if row is None else str(row[0] or "")


def skill_active_display_rows_any() -> list:
    """全部 active 技能的 (skill_name, display_name, scope, owner_id) 行（任意拓扑）。

    批量显示名映射用；过滤只有 `is_active=1`，不带 scope 条件 —— 档位优先级由
    调用方在 Python 侧判定（他人 user 档 / 他仓 repo 档不写映射），与原批量 SQL
    逐字一致。
    """
    return read_all_any("skill_active_display_rows")


def skill_agent_type_by_priority_any(skill_name: str, repo_key: str = "") -> str:
    """按技能名取「本仓 repo → official → 其它仓 repo → 其它」优先级首行的 agent_type。

    过滤与排序口径照抄原语句：`skill_name` + `is_active=1`，`repo_key` 作
    `owner_id` 参与 CASE 优先级；空仓键不特判（那一支永不命中，与原实现一致）。
    无行 / 空技能名返回空串（原实现同样回退空串，不做异常上抛）。
    """
    if not skill_name:
        return ""
    row = read_one_any("skill_agent_type_by_priority", (skill_name, repo_key or ""))
    return str(row[0] or "") if row else ""


def skill_rebind_candidate_rows_any(skill_name: str, repo_key: str,
                                    agent_type: str = "", limit: int = 5) -> list[tuple]:
    """可改绑去向行 `(id, skill_name, scope, agent_type)`：本仓 repo 优先于 official。

    `agent_type` 为空走不带类型谓词的登记语句，非空走带 `agent_type=?` 的版本；
    两条具名查询把 SQL 完整留在本域，调用方不接收也不拼接 where 片段。`limit` 参数化绑定
    （原实现即 `LIMIT ?`）。空技能名直接返回空列表（原实现的早退分支）。
    """
    if not skill_name:
        return []
    if agent_type:
        rows = read_all_any("skill_rebind_candidates_typed",
                            (skill_name, repo_key, agent_type, int(limit)))
    else:
        rows = read_all_any("skill_rebind_candidates", (skill_name, repo_key, int(limit)))
    return [tuple(r) for r in rows]


def get_meta_value_any(key: str) -> str:
    """读 meta 配置值（任意拓扑；不存在返回空串）。"""
    row = read_one_any("meta_value", (key,))
    return (row[0] or "") if row else ""


def set_meta_value_any(key: str, value: str) -> None:
    """写 meta 配置值（任意拓扑）：**单语句**幂等 upsert。

    存在性只由主键回答，不看 UPDATE 的 rowcount（MySQL 计「实际改变的行」，
    同值重写返回 0；SQLite 计「匹配行」——同一份两段式实现在 SQLite 上全绿、
    在 MySQL 上必炸，2026-11-21 每次启动一条 1062 实测为证）。
    """
    with _any_cursor(write=True) as c:
        c.execute(_any_sql("meta_upsert"), (key, value))


def set_meta_if_absent(key: str, value: str) -> bool:
    """meta 幂等插入（任意拓扑）：键已存在不动，返回是否真的写入。"""
    return exec_any("meta_insert_absent", (key, value)) > 0


def set_meta_values_any(items) -> int:
    """批量写 meta 配置（任意拓扑，**单事务**）：返回写入的 key 数。

    参数形如 `[("vcs_providers_config", json_str), ("global_bot_gitee_token", "x"), ...]`，
    同 key 后者覆盖前者（按传入顺序）。

    为什么是「INSERT OR IGNORE → UPDATE」而不是 REPLACE：REPLACE 走删-插语义，
    以后 meta 增列会被静默重置；而「UPDATE 命中但值未变 → rowcount=0」在 MySQL
    下会被误判成「行不存在」再 INSERT 撞主键，所以顺序固定为先补行、后改值。
    """
    pairs = [(str(k), "" if v is None else str(v)) for k, v in (items or []) if str(k or "")]
    if not pairs:
        return 0
    with _any_tx() as c:
        for key, value in pairs:
            c.execute(_any_sql("meta_insert_absent"), (key, value))
            c.execute(_any_sql("meta_upsert_update"), (value, key))
    return len(pairs)


def merge_meta_json_any(key: str, patch: dict, base: dict | None = None,
                        extra: dict | None = None) -> dict:
    """读-合并-写 meta 里的 JSON 对象（任意拓扑，**同一事务**），返回合并结果。

    合并顺序：`base`（代码内默认卡）→ meta 现有 JSON → `patch`（本次提交），
    即「默认兜底、存量为主、本次覆盖」。`extra` 里的 key/value（client_id /
    client_secret 等凭据）在同一事务内一并 upsert，**空值跳过**——编辑面「留空=不改」
    是原实现口径（`if cid: ...`），空白凭据从不清空存量。

    读改写放在一个事务里，是为了消除原实现「先读后写、中间释放锁」的丢配置窗口
    （并发两次保存时后写者会用陈旧快照覆盖前者的渠道）。存量 JSON 解析失败按
    「无存量」降级并留 debug 日志，不阻断保存。
    """
    extra_pairs = [(str(k), str(v)) for k, v in (extra or {}).items()
                   if str(k or "") and str(v or "")]
    with _any_tx() as c:
        c.execute(_any_sql("meta_value"), (key,))
        row = c.fetchone()
        merged = dict(base or {})
        raw = (row[0] or "") if row else ""
        if raw:
            try:
                loaded = json.loads(raw)
            except Exception as exc:  # noqa: BLE001 - 存量脏值降级为「无存量」
                log.debug(f"meta json parse failed: {key}: {exc}")
                loaded = None
            if isinstance(loaded, dict):
                merged.update(loaded)
        merged.update(patch or {})
        payload = json.dumps(merged, ensure_ascii=False)
        c.execute(_any_sql("meta_insert_absent"), (key, payload))
        c.execute(_any_sql("meta_upsert_update"), (payload, key))
        for extra_key, extra_value in extra_pairs:
            c.execute(_any_sql("meta_insert_absent"), (extra_key, extra_value))
            c.execute(_any_sql("meta_upsert_update"), (extra_value, extra_key))
    return merged


def mutate_meta_json_any(key: str, mutator) -> dict:
    """读-改-写 meta 里的 JSON 对象（任意拓扑，**同一事务**）。

    `mutator` 收到当前 JSON 对象（缺失/脏值降级为 `{}`），返回要落库的新对象。
    与 `merge_meta_json_any` 的区别是调用方可以按业务条件修改嵌套结构，而不是
    只做一层浅覆盖；读写在同一事务里，供跨进程状态机（如告警抑制基线）使用。
    """
    with _any_tx() as c:
        c.execute(_any_sql("meta_value"), (key,))
        row = c.fetchone()
        raw = (row[0] or "") if row else ""
        loaded = {}
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception as exc:  # noqa: BLE001 - 存量脏值按「无存量」处理
                log.debug(f"meta json parse failed: {key}: {exc}")
                parsed = None
            if isinstance(parsed, dict):
                loaded = parsed
        result = mutator(loaded)
        if not isinstance(result, dict):
            result = {}
        payload = json.dumps(result, ensure_ascii=False)
        c.execute(_any_sql("meta_insert_absent"), (key, payload))
        c.execute(_any_sql("meta_upsert_update"), (payload, key))
    return result


_FEATURED_SKILL_COLS = ("id", "skill_name", "display_name", "description", "agent_type",
                        "is_featured", "like_count", "category_id",
                        "cat_l1_id", "cat_l2_id", "tags", "summary")


def _featured_skill_row(r) -> dict[str, Any]:
    return {"id": r[0], "skill_name": r[1], "display_name": r[2] or r[1],
            "description": r[3] or "", "agent_type": r[4] or "",
            "is_featured": r[5], "like_count": r[6], "category_id": r[7] or 0,
            "cat_l1_id": (r[8] if len(r) > 8 else 0) or 0,
            "cat_l2_id": (r[9] if len(r) > 9 else 0) or 0,
            "tags": (r[10] if len(r) > 10 else "") or "",
            "summary": (r[11] if len(r) > 11 else "") or ""}


def list_featured_skills_any(ordered_ids: list[int] | None = None, limit: int = 5) -> list[dict]:
    """精选技能（任意拓扑）：口径与 `list_featured_skills` 完全一致。

    ordered_ids 非空按其顺序（管理台排序），缺失的按 like_count 降序追加；为空则纯 like_count 降序。
    """
    lim = max(0, int(limit))
    if not lim:
        return []
    sel = (f"SELECT {', '.join(_FEATURED_SKILL_COLS)} FROM skill "
           "WHERE is_active=1 AND is_featured=1 AND scope='official'")
    out: list[dict] = []
    with _any_cursor() as c:
        if ordered_ids:
            ids = [int(i) for i in ordered_ids]
            ph = ",".join(["?"] * len(ids))
            c.execute(f"{sel} AND id IN ({ph})", tuple(ids))
            rows = {r[0]: r for r in c.fetchall()}
            for item_id in ids:
                r = rows.get(item_id)
                if r:
                    out.append(_featured_skill_row(r))
            if len(out) < lim:
                c.execute(f"{sel} AND id NOT IN ({ph}) ORDER BY like_count DESC", tuple(ids))
                out.extend(_featured_skill_row(r) for r in c.fetchall())
        else:
            c.execute(f"{sel} ORDER BY like_count DESC LIMIT ?", (lim,))
            out = [_featured_skill_row(r) for r in c.fetchall()]
    return out[:lim]


# ---------- P4 洞察看板聚合原语（insight 只读分析域的唯一取数口） ----------
#
# 背景：三库独立后 insight 是纯只读分析域，看板里的 agent_tasks / runtime_credentials /
# events / agent_runtimes / devops_agent_session / issue 都归 runtime 所有。直接把 SQL
# 留在 insight 里会让 insight 进程在独立拓扑下命中 1146（无跨库视图）。
#
# 约定（与 `_ANY_QUERIES` 同族）：
# - 一律走 `_any_cursor`：runtime 自有 DSN 优先，单库/测试拓扑回落进程主库——
# 因此调用方**不需要** if/else 双路径，单库与三库行为同源；

# - `?` 占位符（mysql_compat 翻译成 `%s`），不写方言私有函数（strftime 除外并带兜底）；
# - 返回 tuple/list/dict 等 JSON 友好类型，**列序 = 原 insight 端 SQL 列序**，
# 保证看板返回结构、分页、排序、字段名一个字都不变；
# - 过滤条件语义与原 SQL 一致：repo_key 候选集（跨平台前缀）+ 组织隔离 org_id。

def _rk_scope(repo_keys, org_id: int = 0, column: str = "repo_key") -> tuple[str, list[Any]]:
    """repo_key 候选集 + 组织隔离的可选过滤片段（` AND ...`）与参数。"""
    sql = ""
    args: list[Any] = []
    keys = [str(k) for k in (repo_keys or []) if k]
    if keys:
        sql += f" AND {column} IN ({','.join(['?'] * len(keys))})"
        args.extend(keys)
    if org_id:
        sql += " AND org_id=?"
        args.append(int(org_id))
    return sql, args


def query_events_any(select: str, where: str = "", params: tuple = (), order_by: str = "",
                     limit: int = 0, offset: int = 0) -> list[tuple]:
    """events 受控查询（任意拓扑）：口径与 `query_events` 完全一致，单库也可用。"""
    _check_select(select)
    if where:
        _check_where(where)
    sql = f"SELECT {select} FROM events"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit:
        sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def event_dashboard_metrics(repo_keys, week_cutoff: str = "") -> dict[str, Any]:
    """仓库看板四个事件指标一次取回（替代 insight 侧 5 条标量 SQL）。

    返回 {total_issues, completed, failed, events_week, avg_duration}：
    - total_issues：DISTINCT issue_id（非空）计数；
    - completed / failed：status 命中计数（auto_resolution 分母的分子分母）；
    - events_week：created_at >= 应用层算好的 cutoff；
    - avg_duration：completed 且 duration>0 的 AVG(duration)，无样本返回 None。
    """
    where = "repo_key IN (" + ",".join(["?"] * max(1, len(repo_keys))) + ")"
    args = tuple(str(k) for k in repo_keys)
    out: dict[str, Any] = {"total_issues": 0, "completed": 0, "failed": 0,
                           "events_week": 0, "avg_duration": None}
    with _any_cursor() as c:
        c.execute(f"SELECT COUNT(DISTINCT issue_id) FROM events WHERE {where} "
                  "AND issue_id!='' AND issue_id IS NOT NULL", args)
        row = c.fetchone()
        out["total_issues"] = int((row or [0])[0] or 0)
        c.execute(f"SELECT COUNT(*) FROM events WHERE {where} AND status='completed'", args)
        row = c.fetchone()
        out["completed"] = int((row or [0])[0] or 0)
        c.execute(f"SELECT COUNT(*) FROM events WHERE {where} AND status='failed'", args)
        row = c.fetchone()
        out["failed"] = int((row or [0])[0] or 0)
        c.execute(f"SELECT COUNT(*) FROM events WHERE {where} AND created_at >= ?",
                  args + (week_cutoff,))
        row = c.fetchone()
        out["events_week"] = int((row or [0])[0] or 0)
        c.execute(f"SELECT AVG(duration) FROM events WHERE {where} AND status='completed' "
                  "AND duration IS NOT NULL AND duration > 0", args)
        row = c.fetchone()
        out["avg_duration"] = (row or [None])[0]
    return out


def dashboard_issue_status_counts(repo_keys=(), org_id: int = 0) -> list[tuple]:
    """issue 级状态分布：每个 issue 取 MAX(id) 那条 task 的状态再计数。"""
    where, args = _rk_scope(repo_keys, org_id)
    with _any_cursor() as c:
        c.execute(
            "SELECT t.status, COUNT(*) FROM ("
            " SELECT issue_id, MAX(id) as max_id FROM agent_tasks"
            " WHERE issue_id IS NOT NULL AND issue_id <> ''" + where +
            " GROUP BY issue_id) latest JOIN agent_tasks t ON t.id = latest.max_id"
            " GROUP BY t.status", tuple(args))
        return [tuple(r) for r in (c.fetchall() or [])]


_WORKER_COLS = ("id, name, device_name, status, last_seen_at, last_ip, "
                "cpu_percent, memory_percent, disk_percent, tmp_percent, "
                "bandwidth_percent, bandwidth_mbps, load_avg, owner_name")


def dashboard_workers(stale_cutoff: str, org_id: int = 0, uname: str = "",
                      repo_key: str = "", repo: str = "") -> list[tuple]:
    """看板 worker（凭据）列表：14 列，列序与 insight 原 SQL 一致。

    可见性口径（与原三份 SQL 逐字对齐）：
    - 非个人组织（org_id>0）：只看 org_id 匹配的凭据；
    - 仓库级看板（repo 非空）：global + 自己的 user + 该 repo 的凭据；
    - 个人组织全局看板：global + 自己的 user。
    三档共同前置：未吊销（status!='revoked'）且 7 天内有心跳。
    """
    base = (f"SELECT {_WORKER_COLS} FROM runtime_credentials WHERE status != 'revoked' "
            "AND last_seen_at IS NOT NULL AND last_seen_at >= ?")
    if org_id:
        sql = base + " AND org_id=? ORDER BY id"
        args: tuple = (stale_cutoff, int(org_id))
    elif repo:
        sql = base + (" AND (scope='global' OR (scope='user' AND owner_name=?) "
                      "OR repo_key=? OR repo_key=?) ORDER BY id")
        args = (stale_cutoff, uname, repo_key, repo)
    else:
        sql = base + " AND (scope='global' OR (scope='user' AND owner_name=?)) ORDER BY id"
        args = (stale_cutoff, uname)
    with _any_cursor() as c:
        c.execute(sql, args)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_runtimes_with_credential(org_id: int = 0) -> list[tuple]:
    """引擎列表 + 绑定凭据（20 列）：列序与 insight 原 LEFT JOIN 完全一致。

    含 revoked/孤儿判定所需的 `rc.status AS cred_status` 与 `rc.id AS cred_pk`：
    调用方据此跳过已吊销凭据的引擎（Issue #417），过滤语义留在调用方。
    """
    sql = ("SELECT ar.id, ar.name, ar.credential_id, ar.status, ar.last_seen_at, ar.provider, "
           "ar.healthy, ar.busy_slots, ar.max_concurrent, ar.version, "
           "rc.name AS rc_name, rc.device_name, rc.status AS cred_status, rc.id AS cred_pk, "
           "ar.host_name, ar.probe_status, ar.probe_latency, ar.probe_last, ar.probe_error, "
           "ar.org_id FROM agent_runtimes ar "
           "LEFT JOIN runtime_credentials rc ON ar.credential_id = rc.id")
    args: tuple = ()
    if org_id:
        sql += " WHERE ar.org_id=?"
        args = (int(org_id),)
    sql += " ORDER BY ar.id"
    with _any_cursor() as c:
        c.execute(sql, args)
        return [tuple(r) for r in (c.fetchall() or [])]


def credential_brief(cred_id) -> tuple | None:
    """凭据摘要 (name, device_name)：仅两列，不含 token_hash；不存在返回 None。"""
    with _any_cursor() as c:
        c.execute("SELECT name, device_name FROM runtime_credentials WHERE id=?", (cred_id,))
        row = c.fetchone()
        return tuple(row) if row else None


def credential_scope_owner(cred_id) -> tuple | None:
    """凭据可见性 (scope, owner_name)：供看板做 user scope 归属过滤。"""
    with _any_cursor() as c:
        c.execute("SELECT scope, owner_name FROM runtime_credentials WHERE id=?", (cred_id,))
        row = c.fetchone()
        return tuple(row) if row else None


def credential_scope_owners(cred_ids) -> dict:
    """批量版 ``credential_scope_owner``：``{credential_id: (scope, owner_name)}``。

    管理台列表按 Provider 逐条判可见性 / LLM scope 会形成 N+1（每 provider 再乘
    绑定 Worker 数）；这里一条 IN 查询取全。缺失 id 不补键——调用方据此区分
    「凭据已删（悬空映射）」与「scope 为空」。
    """
    ids = sorted({int(x) for x in (cred_ids or []) if int(x or 0) > 0})
    if not ids:
        return {}
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute("SELECT id, scope, owner_name FROM runtime_credentials "
                  "WHERE id IN (" + ph + ")", tuple(ids))
        return {int(r[0]): (r[1], r[2]) for r in (c.fetchall() or []) if r}


def runtime_credential_owner_context(cred_id) -> dict:
    """{scope, owner_name, org_id} for a runtime credential; {} when absent.

    Cross-domain read-side contract for mgmt authorization (provider attach):
    mgmt must not read the runtime-owned credential table directly.
    """
    try:
        _cid = int(cred_id)
    except (TypeError, ValueError):
        return {}
    if _cid <= 0:
        return {}
    with _any_cursor() as c:
        try:
            c.execute("SELECT scope, owner_name, org_id FROM runtime_credentials WHERE id=?",
                      (_cid,))
            row = c.fetchone()
        except Exception:  # noqa: BLE001 - 旧库无 org_id 列时退回两列口径
            c.execute("SELECT scope, owner_name FROM runtime_credentials WHERE id=?", (_cid,))
            row = c.fetchone()
            if not row:
                return {}
            return {"scope": str(row[0] or ""), "owner_name": str(row[1] or ""),
                    "org_id": ""}
    if not row:
        return {}
    return {"scope": str(row[0] or ""), "owner_name": str(row[1] or ""),
            "org_id": str(row[2] or "")}


def task_event_map() -> list[tuple]:
    """(issue_id, event_seq) → (task_id, runtime_id) 映射源：timeline 一次取全。"""
    with _any_cursor() as c:
        c.execute("SELECT issue_id, event_seq, id, runtime_id FROM agent_tasks "
                  "WHERE issue_id IS NOT NULL AND issue_id <> ''")
        return [tuple(r) for r in (c.fetchall() or [])]


def runtime_device_map() -> list[tuple]:
    """引擎 → 设备名映射源 (ar.id, ar.name, ar.credential_id, rc.device_name, ar.host_name)。"""
    with _any_cursor() as c:
        c.execute("SELECT ar.id, ar.name, ar.credential_id, rc.device_name, ar.host_name "
                  "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc "
                  "ON ar.credential_id = rc.id")
        return [tuple(r) for r in (c.fetchall() or [])]


def runtime_locality(runtime_id) -> tuple | None:
    """引擎本地性判定源 (credential_id, last_ip)；runtime 行不存在返回 None。

    改造前调用方连查两次（agent_runtimes → runtime_credentials），第二句在无凭据行时
    返回 None 行 → 判定为「非本地」；LEFT JOIN 的行不存在语义与之等价。
    「credential_id=0 → 本机直连」「last_ip 前缀 127. → 本机 worker」属业务口径，留在调用方。
    """
    row = read_one_any("runtime_locality", (runtime_id,))
    return tuple(row) if row else None


def runtime_engine_name(runtime_id) -> str:
    """引擎名（agent_runtimes.name）；行不存在返回空串（兜底文案由调用方决定）。"""
    row = read_one_any("runtime_engine_name", (runtime_id,))
    return str(row[0] or "") if row else ""


def agent_sessions_with_runtime(repo_keys) -> list[tuple]:
    """看板 Agent 卡片会话行 (agent_type, runtime.name, status, last_active_at, enable,
    credential.status)：6 列，列序与 insight 原三表 JOIN 一致。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT s.agent_type, r.name, s.status, s.last_active_at, s.enable, "
            "COALESCE(rc.status,'') FROM devops_agent_session s "
            "LEFT JOIN agent_runtimes r ON s.runtime_id=r.id "
            "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
            f"WHERE s.repo_key IN ({ph}) ORDER BY s.agent_type", tuple(keys))
        return [tuple(r) for r in (c.fetchall() or [])]


def efficiency_issue_contrib(repo_keys) -> list[tuple]:
    """能效看板 issue 侧聚合 (creator, assignee, user_id, count, completed)。

    分组口径：COALESCE(NULLIF(created_by,''),'') / COALESCE(assignee,'') /
    COALESCE(user_id,0)，排除子任务行（is_subtask_mode=1）。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT COALESCE(NULLIF(created_by,''), '') AS creator,"
            " COALESCE(assignee,'') AS assignee, COALESCE(user_id,0),"
            " COUNT(*), SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END)"
            f" FROM issue WHERE repo_key IN ({ph}) AND is_subtask_mode=0"
            " GROUP BY creator, assignee, COALESCE(user_id,0)", tuple(keys))
        return [tuple(r) for r in (c.fetchall() or [])]


def task_attribution_row_any(task_id: str):
    """任务归属五元组 `(repo_key, agent_type, runtime_id, user_id, issue_id)`；无行 None。

    任意拓扑（自有 DSN → db_registry，单库/测试 → 进程库）。列序与原调用点兜底 SQL
    逐字一致，调用方按下标解包；`scene_id` 之类的派生口径留在调用方，不下沉到本域。
    """
    tid = str(task_id or "")
    if not tid:
        return None
    row = read_one_any("task_attribution_by_id", (tid,))
    if isinstance(row, dict):
        return (row.get("repo_key"), row.get("agent_type"), row.get("runtime_id"),
                row.get("user_id"), row.get("issue_id"))
    return row


def task_issue_attribution(task_ids) -> list[tuple]:
    """任务 → 需求归属链 (task_id, created_by, assignee, user_id, is_subtask_mode, issue_id)。

    单条 JOIN 承载不了分块（SQLite 变量上限），故分块落在 owner 域内部：
    调用方只给 task_id 列表，500 一段，返回顺序与入参一致。
    """
    ids = [int(t) for t in (task_ids or [])]
    if not ids:
        return []
    out: list[tuple] = []
    with _any_cursor() as c:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT t.id, i.created_by, i.assignee, COALESCE(i.user_id, 0), "
                "i.is_subtask_mode, i.id FROM agent_tasks t LEFT JOIN issue i "
                "ON i.repo_key = t.repo_key AND i.issue_number = "
                f"CAST(SUBSTR(t.issue_id, 2) AS INTEGER) WHERE t.id IN ({ph})",
                tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


# ── 能效看板取数原语（insight/observability/efficiency 的唯一取数口）──────
#
# issue / agent_tasks 归本域。原实现在 insight 的能效看板模块里用调用方游标直发
# 这三条 SQL：三库拓扑下 insight 进程库没有这两张表（视图 0）→ 1146，看板十张卡
# 里 issue 侧（②③①⑥⑤⑦⑧⑨⑩ 基础数据）全空、⑨⑩ 只剩「未分配」。
# 列序与原语句逐字一致（调用方按下标解包）；分块 500/批（原 issue 语句一次带走
# 全部 repo_key，仓库候选通常 1~3 个，分块只为 SQLite 变量上限，行集合不变）。

_EFFICIENCY_CHUNK = 500


def efficiency_issue_rows(repo_keys, cursor: Any = None) -> list[tuple]:
    """看板 issue 轻量行 (status, created_at, completed_at, created_by, assignee, user_id)。

    子任务行排除（`is_subtask_mode=0`，NULL 同样不计 —— SQL 三值逻辑原样保留）。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[tuple] = []
    with _owner_cursor(cursor) as c:
        for i in range(0, len(keys), _EFFICIENCY_CHUNK):
            part = keys[i:i + _EFFICIENCY_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT status, created_at, completed_at, created_by, assignee, user_id"
                f" FROM issue WHERE repo_key IN ({ph}) AND is_subtask_mode=0", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def efficiency_issue_detail_rows(repo_keys, cursor: Any = None) -> list[tuple]:
    """看板下钻 issue 详情行（10 列，列序与原查询逐字一致，含 COALESCE 默认值）。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[tuple] = []
    with _owner_cursor(cursor) as c:
        for i in range(0, len(keys), _EFFICIENCY_CHUNK):
            part = keys[i:i + _EFFICIENCY_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT issue_number, title, status, COALESCE(stage,''), COALESCE(scene_id,''),"
                " created_at, completed_at, COALESCE(created_by,''), COALESCE(assignee,''),"
                " COALESCE(user_id,0)"
                f" FROM issue WHERE repo_key IN ({ph}) AND is_subtask_mode=0", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def efficiency_task_rows(repo_keys, cursor: Any = None) -> list[tuple]:
    """看板任务交付行 (status, started_at, completed_at, agent_type)。

    时间列原是带时区 UTC ISO，减法的时区抵消口径留在调用方；这里只负责取数。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    out: list[tuple] = []
    with _owner_cursor(cursor) as c:
        for i in range(0, len(keys), _EFFICIENCY_CHUNK):
            part = keys[i:i + _EFFICIENCY_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(
                "SELECT status, started_at, completed_at, agent_type"
                f" FROM agent_tasks WHERE repo_key IN ({ph})", tuple(part))
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


# ── 任务轨迹重建原语（insight/observability/trace 的唯一取数口）──────────────
#
# 轨迹把「任务 → 消息步骤 → 引擎标注 → 流水线事件」拼成一条时间线，四张表
# （agent_tasks / task_messages / events / agent_runtimes×runtime_credentials）
# 全归本域。insight 侧只保留确定性 trace id 生成、时间换算与可见性过滤（业务语义），
# SQL 一律在此：三库拓扑下 insight 进程没有这些表（无视图 → 1146），单库测试拓扑
# 也必须跑同一份语句，因此全部走 `_any_cursor`（自有 DSN 优先，未配回落进程主库）。

_TRACE_TASK_COLS = ("id", "agent_type", "status", "issue_id", "repo_key", "runtime_id",
                    "event_seq", "created_at", "started_at", "completed_at", "errors",
                    "stderr", "result_text", "trace_id", "pipeline_trace_id")
_TRACE_TASK_SELECT = ", ".join(_TRACE_TASK_COLS)
_TRACE_STEP_COLS = ("seq", "type", "tool", "content", "input_json", "output", "created_at")
_TRACE_EVENT_COLS = ("seq", "event_type", "actor", "issue_id", "title", "status", "created_at")
_TRACE_IN_CHUNK = 500


def _trace_dicts(cols: tuple, rows) -> list[dict[str, Any]]:
    """行 → dict（列名由本文件定义，列序即契约）。"""
    return [dict(zip(cols, r)) for r in (rows or [])]


def trace_unstamped_tasks(limit: int = 5000) -> list[tuple]:
    """待回填 trace id 的任务 [(id, repo_key, issue_id)]（原 `trace_id IS NULL OR ''` 口径）。"""
    return [tuple(r) for r in read_all_any("trace_tasks_unstamped", (int(limit),))]


def stamp_task_traces_any(pairs: list[tuple]) -> int:
    """批量补写 agent_tasks 的 trace_id / pipeline_trace_id（任意拓扑，单事务，幂等）。

    与 `stamp_task_traces`（自有 DSN 版、`%s` 方言）差别只有连接与方言：同一批在一个
    事务里提交（原来靠调用方 db_lock + 末尾 commit），单条脏 id 只跳过该条不阻断整批。
    返回真正改到的行数（rowcount；写不存在的任务不计，比旧口径「每执行一行 +1」更准）。
    """
    if not pairs:
        return 0
    done = 0
    with _any_tx() as c:
        for tid, tid_trace, ptrace in pairs:
            try:
                cur = c.execute(_any_sql("trace_task_stamp"), (tid_trace, ptrace, str(tid)))
                done += int(getattr(cur, "rowcount", 0) or 0)
            except Exception as exc:  # noqa: BLE001 - 单条脏数据不阻断整批回填
                log.debug(f"trace stamp skipped task={tid}: {exc}")
    return done


def trace_tasks_for_trace(trace: str) -> list[dict[str, Any]]:
    """按 trace 值取任务行（trace_id 或 pipeline_trace_id 命中），列序 = 原 insight SQL。"""
    t = str(trace or "")
    with _any_cursor() as c:
        c.execute(f"SELECT {_TRACE_TASK_SELECT} FROM agent_tasks "
                  "WHERE trace_id=? OR pipeline_trace_id=? ORDER BY created_at", (t, t))
        return _trace_dicts(_TRACE_TASK_COLS, c.fetchall())


def trace_tasks_for_task(task_id: str) -> list[dict[str, Any]]:
    """任务号 → 该任务整条流水线（同 trace / pipeline 的其他任务一并返回）。

    先按 id 定位它的 trace_id / pipeline_trace_id，再按候选集取行；定位不到 → 空列表
    （原口径：不回落全表扫描，未知任务号与「不存在」等价）。
    """
    tid = str(task_id or "")
    if not tid:
        return []
    got = read_one_any("trace_task_trace_ids", (tid,))
    if not got:
        return []
    keys = [k for k in (tid, got[0] or "", got[1] or "") if k]
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT {_TRACE_TASK_SELECT} FROM agent_tasks "
                  f"WHERE trace_id IN ({ph}) OR pipeline_trace_id IN ({ph}) OR id=? "
                  "ORDER BY created_at", tuple(keys + keys + [tid]))
        return _trace_dicts(_TRACE_TASK_COLS, c.fetchall())


def trace_task_steps(task_id: str, limit: int) -> list[dict[str, Any]]:
    """任务消息步骤（按 seq 升序；LIMIT 由调用方给，原 STEP_LIMIT 口径）。"""
    return _trace_dicts(_TRACE_STEP_COLS,
                        read_all_any("trace_task_messages", (str(task_id), int(limit))))


def trace_runtime_label(runtime_id: int) -> dict[str, str]:
    """引擎标注 {engine, device}：name 优先退 provider，设备名退凭据 name；无行 → 空 dict。"""
    row = read_one_any("trace_runtime_label", (int(runtime_id),))
    if not row:
        return {}
    return {"engine": str(row[0] or ""), "device": str(row[1] or "")}


def strip_task_diagnostics(errors_raw) -> str:
    """去掉 agent_tasks.errors 里 diagnostic=True 的条目（#2790 token 诊断等）。

    `errors` 既是诊断通道又是失败原因来源：诊断条目不得抢占「真实原因」。
    实现唯一权威在 runtime 域（`service._strip_task_diagnostics`），此处只做
    **跨域公共原语**转发——insight（trace）/ routes（事件详情）不再各写一份口径。
    解析失败 / 非 JSON / 非 list → 原样返回（历史兼容）。
    """
    from src.domains.runtime.engine.service import _strip_task_diagnostics
    return _strip_task_diagnostics(errors_raw)


def summarize_task_errors(errors_raw, limit: int = 5) -> list[str]:
    """任务失败归因摘要：`agent_tasks.errors` → 展示用字符串列表（最多 limit 条）。

    事件详情 `task_errors`（#494）用：诊断条目先按统一口径滤掉，再逐条 str 截断 500；
    非 JSON 纯文本原样透传，空值 → 空列表。
    """
    _kept = strip_task_diagnostics(errors_raw)
    if not _kept:
        return []
    try:
        _parsed = json.loads(str(_kept))
    except (ValueError, TypeError):
        return [str(_kept)[:500]]
    if isinstance(_parsed, list):
        _out = [str(e)[:500] for e in _parsed if str(e).strip()]
    else:
        _out = [str(_kept)[:500]]
    return _out[:max(0, int(limit))]


def trace_events_by_seq(seqs) -> list[dict[str, Any]]:
    """同一流水线的事件上下文（seq 候选集，按 seq 升序）。

    seq 列表可能上千（单任务步骤上限 200，流水线再乘任务数），按 500 分块；
    跨块结果最后再整体按 seq 排序，保证与单条 `ORDER BY seq` 的输出顺序一致。
    """
    ids = [int(s) for s in (seqs or []) if s]
    if not ids:
        return []
    out: list[dict[str, Any]] = []
    with _any_cursor() as c:
        for i in range(0, len(ids), _TRACE_IN_CHUNK):
            part = ids[i:i + _TRACE_IN_CHUNK]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT {', '.join(_TRACE_EVENT_COLS)} FROM events "
                      f"WHERE seq IN ({ph}) ORDER BY seq", tuple(part))
            out.extend(_trace_dicts(_TRACE_EVENT_COLS, c.fetchall()))
    if len(ids) > _TRACE_IN_CHUNK:
        out.sort(key=lambda r: r["seq"])
    return out



def ensure_issue_card(repo_key: str, issue_number, assignee: str = "",
                      um_column: str = "gitcode_user",
                      title: str = "", description: str = "",
                      creator: str = "") -> bool:
    """issue 卡片行建档（幂等）：无行则建最小行（status='active'）。返回是否新建。

    title/description/creator 为建单时已知的卡片字段；ensure_issue_task 复用分支
    不回填 description、created_by 仅在空值时补写，故须在此一并落库。
    creator 缺失时 created_by 回退 assignee（沿用既有最小行语义）。

    user_id 的解析归 **mgmt**（unified_user_mapping + grape_accounts 校验）：原来的
    `INSERT ... SELECT COALESCE((SELECT m.user_id ... EXISTS(账号表校验)))`
    是跨域子查询，三库独立后无法执行；改为先取 user_id（mgmt 原语）再插入（本域）。
    """
    if read_one_any("issue_card_exists", (repo_key, issue_number)):
        return False
    from src.domains.mgmt import public as _mgmt_uid

    try:
        _uid = _mgmt_uid.mapped_user_id(assignee, um_column=um_column)
    except Exception as exc:  # noqa: BLE001 - 身份解析失败按 "无绑定用户" 处理（原 COALESCE 语义）
        log.warning(f"ensure_issue_card: user_id lookup failed ({assignee}): {exc}")
        _uid = 0
    # 合成判定与 stage 取值走 kernel.issue_ident 单一来源（与建档
    # issues_center / routes.tasks 及迁移同源），此处不再内联复制判定。
    _stage = card_stage_for_new_issue(issue_number)
    _created_by = (creator or "").strip() or assignee
    try:
        exec_any("issue_card_ensure_insert_plain",
                 (_uid, assignee, repo_key, issue_number, _stage, title, description, _created_by))
        return True
    except Exception:
        # 并发下唯一键冲突 → 行已由对端建好，等同"无行才建"的幂等语义
        return False

def update_issue_card_fields(repo_key: str, issue_number, fields: dict,
                             touch_updated_at: bool = True) -> int:
    """按 repo_key+issue_number 更新 issue 卡片行（列名白名单由调用方传固定字段名）。"""
    if not fields:
        return 0
    sets = ", ".join(f"{k}=?" for k in fields)
    if touch_updated_at:
        sets += ", updated_at=datetime('now')"
    params = list(fields.values()) + [repo_key, issue_number]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE issue SET {sets} WHERE repo_key=? AND issue_number=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)

def _enc_session_token(value: str) -> str:
    """devops_agent_session.repo_gitcode_token 写侧信封加密（空串直通）。

    2026-12-19：该列属仓库级 bot token 缓存，落库不得明文；读侧在
    ``im/vod_handler_async._decrypt_session_token`` 统一解密（明文行原样返回，
    所以加密是新写入口径、存量由迁移 202612190003 回填）。
    """
    if not value:
        return ""
    try:
        from src.domains.mgmt.public import repo_secret_encrypt as _enc

        return _enc(value)
    except Exception as e:  # noqa: BLE001 - 会话建立不被阻断，但绝不把明文落库
        log.warning(f"_enc_session_token failed, dropping session token: {type(e).__name__}: {e}")
        return ""


def ensure_agent_session(session_id: str, repo_key: str, agent_type: str, runtime_id: int = 0,
                         skill: str = "", skill_id: int = 0, repo_gitcode_token: str = "",
                         status: str = "idle", enable: int = 1,
                         subscribe_events: str = "[]", engine_uid: str = "",
                         uid_written: list | None = None) -> int:
    """建 repo 级 agent 会话行（id 由调用方生成，保证主键稳定）。返回 1=新建 / 0=已存在。

    uid_written: 可选出参——[bool] 收到 engine_uid 是否实际写入（旧库缺列降级时 False）。

    幂等由 SQL 侧的 OR IGNORE 保证。返回值必须**读游标** rowcount：exec_any 在自有 DSN 路径上
    返回的是 pymysql execute() 的 int（恒 0），拿它当「新建/已存在」判据永远得到 0。
    此前这里返回 None，而同名旧定义（本文件顶部，已删除）返回 rowcount —— 两个定义共存时
    后者覆盖前者，调用方拿到的返回值语义完全取决于定义顺序。
    """
    with _any_cursor(write=True) as c:
        # (T10)：engine_uid 双写轨道；旧库缺列（迁移未跑）降级 legacy INSERT
        _uid_ready = False
        try:
            _uid_ready = "engine_uid" in {r[1] for r in c.execute(
                "PRAGMA table_info(devops_agent_session)").fetchall()}
        except Exception:
            _uid_ready = False
        if _uid_ready:
            c.execute(_ANY_QUERIES["devops_agent_session_insert_uid"],
                      (session_id, repo_key, agent_type, runtime_id, engine_uid or "",
                       skill, skill_id, _enc_session_token(repo_gitcode_token), status, enable, subscribe_events))
            if uid_written is not None:
                uid_written.append(True)
        else:
            if uid_written is not None:
                uid_written.append(False)
            c.execute(_ANY_QUERIES["devops_agent_session_insert"],
                      (session_id, repo_key, agent_type, runtime_id, skill, skill_id,
                       _enc_session_token(repo_gitcode_token), status, enable, subscribe_events))
        return int(getattr(c, "rowcount", 0) or 0)

def update_agent_session_fields(session_id: str, fields: dict,
                                touch_last_active: bool = True) -> int:
    """按 id 更新 devops_agent_session（动态字段集；last_active_at 默认同步刷新）。"""
    if not fields:
        return 0
    # 2026-12-19：token 列写侧加密（与 ensure_agent_session 同口径）
    if "repo_gitcode_token" in fields:
        fields = {**fields,
                  "repo_gitcode_token": _enc_session_token(fields.get("repo_gitcode_token") or "")}
    sets = ", ".join(f"{k}=?" for k in fields)
    if touch_last_active:
        sets += ", last_active_at=datetime('now')"
    params = list(fields.values()) + [session_id]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE devops_agent_session SET {sets} WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)

def delete_agent_sessions(repo_key: str, agent_type: str = "") -> int:
    """删 repo 级 agent 会话；agent_type 为空 → 删该仓库全部（返回删除行数）。"""
    if agent_type:
        return exec_any("devops_agent_session_delete_by_repo_agent", (repo_key, agent_type))
    return exec_any("devops_agent_session_delete_by_repo", (repo_key,))

def update_issue_agent_session_fields(session_id: str, fields: dict,
                                      touch_last_active: bool = True) -> int:
    """按 id 更新 issue_agent_session（动态字段集；last_active_at 默认同步刷新）。"""
    if not fields:
        return 0
    sets = ", ".join(f"{k}=?" for k in fields)
    if touch_last_active:
        sets += ", last_active_at=datetime('now')"
    params = list(fields.values()) + [session_id]
    with _any_cursor(write=True) as c:
        cur = c.execute(f"UPDATE issue_agent_session SET {sets} WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)




@contextmanager
def _any_tx():
    """运行域组合写的任意拓扑事务游标（多语句原子）。"""
    if db_registry.uses_own_dsn("runtime"):
        with db_registry.transaction("runtime") as c:
            yield c
        return
    from src.kernel.session_manager import db as _pdb, db_lock as _plock

    with _plock:
        c = _pdb.cursor()
        try:
            yield c
            _pdb.commit()
        except Exception:
            try:
                _pdb.rollback()
            except Exception as exc:  # noqa: BLE001 - 回滚失败不掩盖原异常
                log.debug(f"runtime public rollback skipped: {exc}")
            raise


def reconcile_engine_references(runtime_ids: list, keep_id: int = 0, reason: str = "") -> dict:
    """Issue #3097：引擎行引用对账的跨域写原语（供 mgmt 等**非 runtime 进程**调用）。

    为什么需要这个原语：引用对账碰的 6 张表（agent_runtimes / agent_tasks /
    agent_type_runtime_pool / engine_capabilities / devops_agent_session /
    chat_agent_session）按 `configs/table_ownership.json` 全归 runtime 库。
    其它进程若拿自己的游标执行这些 SQL，三库拓扑下每条都是 1146 —— 因此跨进程调用
    必须落到 **runtime 域连接**上：`_any_tx()` 在自有 DSN 时开 runtime 真事务连接
    （独立提交，调用方事务不含这些表的写），单库/复用进程库时回落进程库。

    判定逻辑在 `engine.refs_reconcile.RuntimeRefReconciler`；本函数只做通道接线。
    """
    from src.domains.runtime.engine.refs_reconcile import reconcile_runtime_references

    with _any_tx() as c:
        return reconcile_runtime_references(c, list(runtime_ids or []), keep_id, reason=reason)


def upsert_chat_config_row(user_id: int, runtime_id: int = 0, skill: str = "",
                           skill_id: int = 0, engine_uid: str = "", plugins=None) -> None:
    """写用户全局 Chat 配置行（`sess-cfg-<uid>`）：先收敛同用户其它配置行，再 upsert。

    Issue #868 (T10)：engine_uid 双写（runtime_id 的 uid 镜像）；旧库缺列降级 legacy upsert。
    Issue #5462：plugins 会话默认插件（JSON 字符串数组）；缺列时同样降级。
    """
    sid = f"sess-cfg-{user_id}"
    _plugins_json = json.dumps(list(plugins or []), ensure_ascii=False)
    with _any_tx() as c:
        c.execute(_any_sql("chat_config_delete_others"), (user_id, sid))
        try:
            _cols = {r[1] for r in c.execute(
                "PRAGMA table_info(chat_agent_session)").fetchall()}
        except Exception:
            _cols = set()
        _uid_ready = "engine_uid" in _cols
        _plugins_ready = "plugins" in _cols
        if _uid_ready and _plugins_ready:
            c.execute(_any_sql("chat_config_upsert_uid"),
                      (sid, user_id, "", runtime_id, engine_uid or "", skill, skill_id, _plugins_json))
        elif _uid_ready:
            c.execute(_any_sql("chat_config_upsert_uid_legacy"),
                      (sid, user_id, "", runtime_id, engine_uid or "", skill, skill_id))
        elif _plugins_ready:
            c.execute(_any_sql("chat_config_upsert_plugins"),
                      (sid, user_id, "", runtime_id, skill, skill_id, _plugins_json))
        else:
            c.execute(_any_sql("chat_config_upsert"),
                      (sid, user_id, "", runtime_id, skill, skill_id))


def join_feishu_chat(chat_id: str, conv_id: str, user_id) -> bool:
    """飞书接入指针原子切换：校验属主 → 清旧持有者 → 设新（同一事务）。

    与原 kernel 实现等价：目标会话不存在或不属于该用户时返回 False，且不做任何写。
    """
    with _any_tx() as c:
        c.execute(_any_sql("conversation_owner"), (conv_id,))
        row = c.fetchone()
        # IM 侧 uid 来自渠道安装/身份表（TEXT：uuid 或 "1"，见 installation_owner_by_app_any 的
        # str 保形），而 chat_conversations.user_id 在 sqlite 是 INTEGER。Python 层比较不做类型
        # 亲和，"1" != 1 会恒定 deny（表现：/chat 选号回「❌ 加入失败」）。统一按字符串比对。
        if not row or str(row[0]) != str(user_id):
            return False
        c.execute(_any_sql("conversation_clear_im_channel"), (chat_id, conv_id))
        c.execute(_any_sql("conversation_set_im_channel"), (chat_id, conv_id))
    return True


_CONV_WRITABLE = {"title", "status", "runtime_session_id", "agent_session_id",
                  "user_gitcode_token", "conv_type", "issue_number", "im_channel_id"}


def update_conversation_fields(conv_id: str, fields: dict) -> int:
    """按 id 更新会话可写列（动态字段集；列名经白名单校验，`updated_at` 同步刷新）。"""
    data = {k: v for k, v in (fields or {}).items() if k in _CONV_WRITABLE}
    if not data:
        return 0
    sets = ", ".join(f"{k}=?" for k in data)
    params = list(data.values()) + [conv_id]
    with _any_cursor(write=True) as c:
        cur = c.execute(
            f"UPDATE chat_conversations SET {sets}, updated_at=datetime('now') WHERE id=?", params)
        return int(getattr(cur, "rowcount", 0) or 0)


def append_chat_message(conversation_id: str, role: str, content: str, task_id: str = "",
                        generate_status=None, plugins=None) -> int:
    """追加一条会话消息，返回自增主键（task_id 为空走三列插入，与原实现分支一致）。"""
    _plugins_json = json.dumps(list(plugins or []), ensure_ascii=False)
    with _any_cursor(write=True) as c:
        if task_id:
            cur = c.execute(_any_sql("message_insert_with_task"),
                            (conversation_id, role, content, task_id, generate_status, _plugins_json))
        else:
            cur = c.execute(_any_sql("message_insert"),
                            (conversation_id, role, content, _plugins_json))
        return int(getattr(cur, "lastrowid", 0) or 0)


def mark_issue_processing(conv_id: str, user_id, repo_key: str, issue_number) -> None:
    """会话收到真实用户消息 → 该用户任务 active→processing（按会话优先，退化按仓库+序号）。"""
    with _any_tx() as c:
        cur = c.execute(_any_sql("issue_processing_by_conversation"), (conv_id, user_id))
        if not getattr(cur, "rowcount", 0):
            c.execute(_any_sql("issue_processing_by_number"), (repo_key, issue_number, user_id))


def upsert_repo_im_binding(chat_id: str, repo_key: str, source: str, bind_by: str,
                           app_id: str) -> int:
    """群 ↔ 仓库绑定 UPSERT：只更新绑定列，保留用户的通知/自动实现开关。"""
    return exec_any("repo_im_binding_upsert",
                    (chat_id, repo_key, source, str(bind_by), app_id))


# ── 运行域表结构引导（表归本域；DDL 落调用方连接，与 mgmt.ensure_user_mapping_schema 同口径）──

CHAT_AGENT_SESSION_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS chat_agent_session (
        id TEXT PRIMARY KEY,
        user_id TEXT DEFAULT '',
        repo_key TEXT DEFAULT '',
        source TEXT, repository TEXT, status TEXT,
        runtime TEXT DEFAULT 'opencode',
        skill TEXT DEFAULT '',
        event_history MEDIUMTEXT DEFAULT '[]',
        created_at TEXT, last_active_at TEXT,
        plugins TEXT DEFAULT ''
    )
"""

REPO_IM_GROUP_BINDING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS repo_im_group_binding (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    im_provider TEXT DEFAULT 'feishu',
    im_chat_id TEXT NOT NULL,
    im_channel_name TEXT DEFAULT '',
    repo_key TEXT NOT NULL,
    bind_by TEXT DEFAULT '',
    im_app_id TEXT DEFAULT '',
    source TEXT DEFAULT '',
    auto_impl_enabled INTEGER DEFAULT 0,
    notify_enabled INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE (im_provider, im_chat_id, im_app_id)
)
"""

#兼容列（老库升级补齐；幂等 ADD，列已存在时由方言层报错并吞掉）
_CHAT_SESSION_LEGACY_COLUMNS = (
    ("skill_id", "INTEGER DEFAULT 0"),
    ("skill", "TEXT DEFAULT ''"),
    ("user_id", "INTEGER DEFAULT 0"),
    ("runtime_session_id", "TEXT DEFAULT ''"),
    ("engine_uid", "VARCHAR(36) DEFAULT NULL"),
    ("plugins", "TEXT DEFAULT ''"),
)
_REPO_IM_LEGACY_COLUMNS = (
    ("auto_impl_enabled", "INTEGER DEFAULT 0"),
    ("notify_enabled", "INTEGER DEFAULT 0"),
    ("im_app_id", "TEXT DEFAULT ''"),
    ("im_provider", "TEXT DEFAULT 'feishu'"),
    ("im_channel_name", "TEXT DEFAULT ''"),
    ("source", "TEXT DEFAULT ''"),
)


def chat_session_ddl() -> str:
    """chat_agent_session 建表 DDL（只读快照，供文档/测试比对）。"""
    return CHAT_AGENT_SESSION_TABLE_SQL


def repo_im_binding_ddl() -> str:
    """repo_im_group_binding 建表 DDL（只读快照，供文档/测试比对）。"""
    return REPO_IM_GROUP_BINDING_TABLE_SQL


def _add_legacy_columns(conn: Any, table: str, columns: tuple) -> None:
    """幂等补列：逐列 ADD，失败只告警（列已存在 / 方言不支持生成列）。"""
    for name, decl in columns:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        except Exception as exc:  # noqa: BLE001 - 列已存在是正常路径
            log.debug(f"legacy column {table}.{name} skipped: {exc}")


def ensure_chat_session_schema(conn: Any) -> None:
    """在调用方连接上引导 chat_agent_session（会话主表）。

    步骤与容错口径与 kernel 原启动块逐条等价：
      1) 旧表 sessions → chat_agent_session（改名；两表并存时搬数据后 DROP 旧表），失败仅告警；
      2) CREATE TABLE IF NOT EXISTS（失败必须抛出，与原启动块一致）；
      3) 条件式与无条件式兼容列补齐（runtime_session_id / runtime_id / skill_id / runtime / skill / user_id）。
    conn 必填（DDL 必须落在调用方所在库，不能走跨域连接）。
    """
    if conn is None:
        raise ValueError("ensure_chat_session_schema 需要调用方连接（本地库引导）")
    try:
        old = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "sessions" in old and "chat_agent_session" not in old:
            conn.execute("ALTER TABLE sessions RENAME TO chat_agent_session")
            conn.commit()
            log.info("Migrated table sessions -> chat_agent_session")
        elif "sessions" in old and "chat_agent_session" in old:
            conn.execute(
                "INSERT OR IGNORE INTO chat_agent_session (id, repo_key, source, repository, "
                "status, event_history, oc_session_id, created_at, last_active_at) "
                "SELECT id, repo_key, source, repository, status, event_history, oc_session_id, "
                "created_at, last_active_at FROM sessions")
            conn.execute("DROP TABLE sessions")
            conn.commit()
            log.info("Migrated sessions rows into chat_agent_session and dropped legacy table")
    except Exception as exc:  # noqa: BLE001 - 迁移失败不阻断启动（原实现同样只告警）
        log.warning(f"Migrate sessions table failed: {exc}")
    conn.execute(CHAT_AGENT_SESSION_TABLE_SQL)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(chat_agent_session)").fetchall()]
        if "runtime_session_id" not in cols:
            conn.execute(
                "ALTER TABLE chat_agent_session ADD COLUMN runtime_session_id TEXT DEFAULT ''")
        if "runtime_id" not in cols:
            conn.execute("ALTER TABLE chat_agent_session ADD COLUMN runtime_id INTEGER DEFAULT 0")
        if "backend" not in cols and "runtime" not in cols:
            conn.execute(
                "ALTER TABLE chat_agent_session ADD COLUMN runtime TEXT DEFAULT 'opencode'")
    except Exception as exc:  # noqa: BLE001 - 方言不支持 PRAGMA 时由下方幂等 ADD 兜底
        log.warning(f"condition-check chat_agent_session columns failed: {exc}")
    _add_legacy_columns(conn, "chat_agent_session", _CHAT_SESSION_LEGACY_COLUMNS)
    try:
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"commit chat_agent_session schema failed: {exc}")


def ensure_repo_im_binding_schema(conn: Any) -> None:
    """在调用方连接上引导 repo_im_group_binding（群↔仓库绑定）。

    步骤：旧表 feishu_bindings 改名（幂等）→ CREATE → 兼容列补齐；废弃表 feishu_users 直接 DROP。
    conn 必填（DDL 必须落在调用方所在库）。
    """
    if conn is None:
        raise ValueError("ensure_repo_im_binding_schema 需要调用方连接（本地库引导）")
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "feishu_bindings" in tables and "repo_im_group_binding" not in tables:
            conn.execute("ALTER TABLE feishu_bindings RENAME TO repo_im_group_binding")
            conn.commit()
            log.info("Migrated table feishu_bindings -> repo_im_group_binding")
    except Exception as exc:  # noqa: BLE001 - 迁移失败不阻断启动
        log.warning(f"Migrate feishu_bindings table failed: {exc}")
    conn.execute(REPO_IM_GROUP_BINDING_TABLE_SQL)
    _add_legacy_columns(conn, "repo_im_group_binding", _REPO_IM_LEGACY_COLUMNS)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "feishu_users" in tables:
            conn.execute("DROP TABLE feishu_users")
            conn.commit()
            log.info("Dropped legacy table feishu_users")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"Drop feishu_users table failed: {exc}")
    try:
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"commit repo_im_group_binding schema failed: {exc}")


# ---------- 迁移期批量回填（跨域 JOIN 的替代：映射由 mgmt 取，回填落本域） ----------

_ORG_BACKFILL_TABLES = ("events", "agent_tasks", "devops_agent_session", "issue")


# ---------- clone 端点契约（clone_endpoint 单点派生的对外出口）----------
try:
    from src.domains.runtime.vcs.clone_endpoint import CloneEndpointError  # noqa: F401
except Exception:  # pragma: no cover - 极端导入失败时给出可捕获的替身
    class CloneEndpointError(RuntimeError):  # type: ignore[no-redef]
        pass


def clone_params(repo_key: str, token: str = "") -> dict:
    """按平台卡派生 clone 参数（provider/owner/repo/clone_url/clone_auth/username）。

    `token` 是本次克隆实际使用的令牌：`basic_password` 平台（gitee）必须提供，
    用户名由令牌派生（Issue #6100）；其余平台忽略该参数。
    """
    from src.domains.runtime.vcs.clone_endpoint import clone_params as _impl

    return _impl(repo_key, token)


def clone_auth(provider: str) -> str:
    """平台卡的 clone_auth 形态（x_access_token | oauth2 | basic_password）。"""
    from src.domains.runtime.vcs.clone_endpoint import clone_auth as _impl

    return _impl(provider)


def clone_url(repo_key: str) -> str:
    """仓库 clone 地址（平台卡派生的唯一实现）。"""
    from src.domains.runtime.vcs.clone_endpoint import clone_url as _impl

    return _impl(repo_key)


def bootstrap_clone_command(repo_key: str, *, depth: int = 0, dest: str = ".",
                            url: str = "") -> str:
    """自举 clone 指令（完整 URL，平台卡派生；供 prompt/takeover 共用）。

    裸 `owner/repo.git` 会被 git 当本地相对路径。
    """
    from src.domains.runtime.vcs.clone_endpoint import bootstrap_clone_command as _impl

    return _impl(repo_key, depth=depth, dest=dest, url=url)


def username_for_token(provider: str, token: str, repo_key: str = "") -> tuple:
    """令牌所属账号名（basic_password 平台用；返回 (username, source)）。"""
    from src.domains.runtime.vcs.clone_identity import username_for_token as _impl

    return _impl(provider, token, repo_key)


def invalidate_clone_identity(provider: str, token: str = "") -> None:
    """清掉令牌→login 解析缓存（令牌轮换后调用；契约出口，别域不得直连内部模块）。"""
    from src.domains.runtime.vcs.clone_identity import invalidate as _impl

    _impl(provider, token)


def proxy_clone_url(repo_key: str, base_url: str) -> str:
    """Git smart-HTTP 代理地址（P0-1 契约出口，供 mgmt 换券端点渲染）。"""
    from src.domains.runtime.vcs.clone_endpoint import proxy_clone_url as _impl

    return _impl(repo_key, base_url)


def resolve_clone_url(repo_key: str, proxy_base: str = "") -> str:
    """clone 实际地址：配置代理时走代理，代理不可用时回落平台卡直连地址。"""
    from src.domains.runtime.vcs.clone_endpoint import resolve_clone_url as _impl

    return _impl(repo_key, proxy_base)


def clone_auth_header(repo_key: str, token: str) -> str:
    """git 传输用的 Authorization 头值（Basic base64(user:token)，按卡的 clone_auth 取用户名）。

    为什么提供在契约里：mgmt 拼克隆命令时不能自己再实现一套 scheme/用户名派生
    （那就是第二个真源），也不能把 token 拼进 URL（进程列表/日志泄漏面）。

    Issue #6100：`basic_password`（gitee）用户名必须由**本次令牌**派生；派生失败时
    `clone_params` 抛 `CloneUsernameUnresolved`，这里不再回退 owner / 占位常量。
    """
    from src.domains.runtime.vcs.clone_endpoint import clone_params as _cp

    p = _cp(repo_key, token)
    scheme = str(p.get("clone_auth") or "x_access_token")
    user = str(p.get("username") or "")
    if not user:
        user = "x-access-token" if scheme == "x_access_token" else (
            "oauth2" if scheme == "oauth2" else "")
    import base64 as _b64

    return "Basic " + _b64.b64encode(f"{user}:{token}".encode()).decode()


def backfill_org_id_by_repo(mapping: dict) -> dict[str, int]:
    """按 repo_key→org_id 映射回填本域表的空 org_id（逐仓库 UPDATE，幂等）。

    Issue #5485：只写 `org_id` 归属列，不得改动类型语义列（如 scene_type）；
    组织场景判定不依赖 org_id，回填前后建单结果必须一致。
    """
    out: dict[str, int] = {}
    if not mapping:
        return out
    with _any_tx() as c:
        for tbl in _ORG_BACKFILL_TABLES:
            n = 0
            for rk, org in mapping.items():
                cur = c.execute(
                    f"UPDATE {tbl} SET org_id=? WHERE repo_key=? AND (org_id='' OR org_id IS NULL)",
                    (org, rk))
                n += int(getattr(cur, "rowcount", 0) or 0)
            out[tbl] = n
    return out


def backfill_skill_category_id(category_map: dict) -> int:
    """技能分类回填（Issue #179）：sub_scene → category_id（映射由 mgmt 取，本域更新）。

    与原实现（本域 UPDATE + 分类表按 slug 关联子查询）等价：无匹配 slug 的技能保持 0。
    """
    total = 0
    if not category_map:
        return total
    with _any_tx() as c:
        for slug, cid in category_map.items():
            cur = c.execute(
                "UPDATE skill SET category_id=? WHERE sub_scene=? AND category_id=0",
                (int(cid), slug))
            total += int(getattr(cur, "rowcount", 0) or 0)
    return total


# ---------- 巡检读/写原语（meta 租约、批量回捞；表归 runtime） ----------

def _meta_lease_expired(value: str, cutoff_iso: str) -> bool:
    """meta 租约值过期判定：`holder|iso` 取时间戳段；兼容历史纯 ISO 值。"""
    if not value:
        return True
    ts = value.split("|", 1)[1] if "|" in value else value
    return ts < cutoff_iso


def claim_meta_lease(key: str, holder: str, new_val: str, cutoff_iso: str) -> bool:
    """meta 键的租约抢占（巡检主选举）：自续约 → 读现值 → CAS → 引导期 INSERT。

    四步必须在**同一事务**内完成（拆分会让两次 UPDATE 之间被他人插入/接管）：
      1) 前缀精确等于 `holder|` 即自续约（substr 而非 LIKE —— holder 含 `_`/`%` 时不误匹配）；
      2) 现值新鲜且非本主 → 让位；
      3) CAS：仅当值仍是刚读到的那份才写；
      4) 行不存在时 INSERT OR IGNORE（并发由主键裁决）。
    """
    with _any_tx() as c:
        cur = c.execute(
            "UPDATE meta SET value=? WHERE key=? AND substr(value,1,?)=?",
            (new_val, key, len(holder) + 1, holder + "|"))
        if int(getattr(cur, "rowcount", 0) or 0) == 1:
            return True
        c.execute("SELECT value FROM meta WHERE key=?", (key,))
        row = c.fetchone()
        cur_val = (row[0] or "") if row else ""
        if cur_val and not _meta_lease_expired(cur_val, cutoff_iso):
            return False
        cur2 = c.execute("UPDATE meta SET value=? WHERE key=? AND value=?",
                         (new_val, key, cur_val))
        if int(getattr(cur2, "rowcount", 0) or 0) == 1:
            return True
        if not cur_val:
            cur3 = c.execute("INSERT INTO meta (key, value) VALUES (?,?)", (key, new_val))
            return int(getattr(cur3, "rowcount", 0) or 0) == 1
        return False


def task_recheck_row(task_id: str):
    """补偿终检读原任务终态 (completed_at, agent_type, result_text)；无行返回 None。

    列序与 api/patrol_compensate.py 原查询逐字一致（调用方按下标解包）。
    """
    return read_one_any("task_recheck_row", (task_id,))


def event_created_ats_by_types(repo_key: str, issue_id: str, types) -> list[tuple]:
    """指定事件类型在该 issue 下的 created_at 列表（类型为 IN 列表，动态占位）。"""
    _types = tuple(types or ())
    if not _types:
        return []
    _ph = ",".join(["?"] * len(_types))
    with _any_cursor() as c:
        c.execute(f"SELECT created_at FROM events WHERE repo_key=? AND issue_id=? "
                  f"AND event_type IN ({_ph})", (repo_key, issue_id, *_types))
        return [tuple(r) for r in (c.fetchall() or [])]


def tasks_result_texts(task_ids, chunk: int = 500) -> dict:
    """按 id 分块回捞 result_text（单块失败不伤其它块：S5 容错口径）。"""
    out: dict = {}
    ids = list(task_ids or [])
    if not ids:
        return out
    with _any_cursor() as c:
        for i in range(0, len(ids), chunk):
            _ids = ids[i:i + chunk]
            _ph = ",".join(["?"] * len(_ids))
            try:
                c.execute(f"SELECT id, result_text FROM agent_tasks WHERE id IN ({_ph})",
                          tuple(_ids))
                for tid, rt in c.fetchall() or []:
                    out[tid] = rt or ""
            except Exception as exc:  # noqa: BLE001 - 单块失败吞掉，其余块照常
                log.warning(f"result_text batch fetch failed (chunk {i // chunk}): {exc}")
    return out


def tasks_completed_page(cutoff: str, last_id: str, chunk: int = 500,
                         last_completed_at: str = "") -> list[tuple]:
    """keyset 分页取候选任务（一页一查询；锁/连接不跨页存活）。

    Issue #4355：runtime 窗分支的游标改为 `(completed_at, id)` 复合二元组，与
    `idx_tasks_status_completed_id(status, completed_at, id)` 列序一致——原
    `id > ? ORDER BY id` 迫使优化器为排序改走 PRIMARY 区间扫描，每页从主键区间
    起点重扫，单轮 ~100s。`last_completed_at` 为空（首屏）时取 cutoff 作起始
    游标：窗口谓词 `completed_at > cutoff` 仍在，与原严格下界语义一致。
    audit 分支（全历史无窗）保持 `id > ? ORDER BY id` 语义不变。
    """
    with _any_cursor() as c:
        if cutoff:
            # 绑定序：(窗口下界, 游标 completed_at ×2, 游标 id, LIMIT)——窗口谓词与
            # 复合游标并存，首屏（last_completed_at 空）游标起点取 cutoff 本身，
            # 严格 `completed_at > cutoff` 的下界语义由窗口谓词保持。
            cursor_ts = last_completed_at or cutoff
            c.execute(_any_sql("tasks_completed_page_cutoff"),
                      (cutoff, cursor_ts, cursor_ts, last_id, int(chunk)))
        else:
            c.execute(_any_sql("tasks_completed_page_all"), (last_id, int(chunk)))
        return [tuple(r) for r in (c.fetchall() or [])]


# ---------- 巡检轮内批量读口（：逐候选 N+1 查询的批量化）----------
#
# 背景（实测归因）：单轮扫描 ~100s 的真实成本不在候选分页（18 页/126ms），而在
# 判定循环里的逐候选单行查询——issue_terminal（4,167 次 × 4.5ms）、
# l2_downstream_exists（233 次 × 85ms，其 SQL 无可用索引 → type=ALL 全表 13 万行）、
# structured_handoff_exists（1,662 次 × 1.7ms，两次查询）。候选数随 7 天窗任务数
# 线性放大。下列函数把同一批键一次性拉回（分块 IN，沿用 tasks_result_texts 的
# 动态占位先例），调用方在轮内建索引后逐条命中，语义与单行查询逐字等价。

def issue_statuses_by_numbers(repo_key: str, numbers, chunk: int = 500) -> dict:
    """批量取 issue 状态：``{issue_number: status}``（同号多行取首行，等价 LIMIT 1）。"""
    out: dict = {}
    nums = [str(n) for n in (numbers or []) if str(n)]
    if not repo_key or not nums:
        return out
    with _any_cursor() as c:
        for i in range(0, len(nums), chunk):
            part = nums[i:i + chunk]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT issue_number, status FROM issue WHERE repo_key=? "
                      f"AND issue_number IN ({ph})", (repo_key, *part))
            for num, status in (c.fetchall() or []):
                out.setdefault(str(num), status or "")
    return out


def task_event_seqs(task_ids, chunk: int = 500) -> dict:
    """批量取任务 event_seq：``{task_id: event_seq}``（缺失键即无行）。"""
    out: dict = {}
    ids = [str(t) for t in (task_ids or []) if str(t)]
    if not ids:
        return out
    with _any_cursor() as c:
        for i in range(0, len(ids), chunk):
            part = ids[i:i + chunk]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT id, event_seq FROM agent_tasks WHERE id IN ({ph})",
                      tuple(part))
            for tid, seq in (c.fetchall() or []):
                out[str(tid)] = int(seq or 0)
    return out


class BatchRows(dict):
    """分块批量读口的结果容器：键值语义不变，额外携带「确认取到结果」的键集合。

    Issue #4355 复审 Required：调用方必须能区分「这一块确实没有行」与「这一块
    没查成功」。块级异常被吞掉（S5 容错限定的是块的隔离，不是结果的真实性），
    若调用方仍按传给读口的键登记缓存，就会把「没查」记成「无证据」——判定从
    「查了但没有」翻转成「没有」，且不再回退单行查询。

    因此以 ``dict`` 子类返回：``completed_keys`` 只收**成功块**覆盖的键（成功块
    内的「无行」也算已确认），失败块的键不进集合，调用方据此回退单行查询。
    普通 dict 语义（下标 / 遍历 / len / setdefault）完全不变，既有 caller 无需
    改动；没有该属性的普通 dict 视为「全部未确认」，调用方一律回退（fail-closed
    到单行查询，语义永远正确，只损失批量收益）。
    """

    __slots__ = ("completed_keys",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.completed_keys: set = set()


def a2a_events_by_issues(pairs, chunk: int = 200) -> "BatchRows":
    """批量取若干 (repo_key, issue_id) 的 a2a_event 行。

    返回 ``{(repo_key, issue_id): [(created_at, agent_type, status, payload), ...]}``
    （列序与 events 侧既有单行查询对齐）。按 repo 分组、按 issue 分块，单块失败
    吞掉其余块照常（S5 容错口径，缺块退化为调用方逐条查询）。

    块级完成情况经 ``BatchRows.completed_keys`` 回给调用方——只含成功块覆盖的键；
    失败块的键缺席即代表「未查」，调用方必须回退单行查询，不得当成「无行」。
    """
    out = BatchRows()
    grouped: dict = {}
    for pair in (pairs or []):
        try:
            rk, iid = pair
        except Exception:  # noqa: BLE001 - 键形状异常跳过
            continue
        rk, iid = str(rk or ""), str(iid or "")
        if rk and iid:
            grouped.setdefault(rk, [])
            if iid not in grouped[rk]:
                grouped[rk].append(iid)
    if not grouped:
        return out
    with _any_cursor() as c:
        for rk, ids in grouped.items():
            for i in range(0, len(ids), chunk):
                part = ids[i:i + chunk]
                ph = ",".join(["?"] * len(part))
                try:
                    c.execute("SELECT issue_id, created_at, agent_type, status, payload "
                              "FROM events WHERE repo_key=? AND event_type='a2a_event' "
                              f"AND issue_id IN ({ph})", (rk, *part))
                    for iid, created, agent, status, payload in (c.fetchall() or []):
                        out.setdefault((rk, str(iid or "")), []).append(
                            (created, agent, status, payload))
                except Exception as exc:  # noqa: BLE001 - 单块失败留其余块
                    log.warning(f"a2a evidence batch fetch failed (repo={rk}): {exc}")
                else:
                    # 只有成功块登记完成标记（含块内确实无行的键）；失败块留空，
                    # 让调用方回退单行查询。
                    out.completed_keys.update((rk, str(_iid or "")) for _iid in part)
    return out


def issue_card_batch(repo_key: str, numbers, chunk: int = 500) -> dict:
    """批量取 issue 卡片关键列：``{issue_number: (stage, parent_issue_id, is_subtask_mode)}``。

    Issue #4355：巡检逐候选调 ``get_issue_stage``（provider/直连 5.6ms/次，单轮 545 次
    ≈ 3.2s）。轮内只需 stage / 子任务归属三个字段，一次分块 IN 拉回即可，调用方按
    issue_id 建索引命中；本函数不替代 get_issue_stage 的完整卡片口径（其余字段仍走
    原读口）。
    """
    out: dict = {}
    nums = [str(n) for n in (numbers or []) if str(n)]
    if not repo_key or not nums:
        return out
    with _any_cursor() as c:
        for i in range(0, len(nums), chunk):
            part = nums[i:i + chunk]
            ph = ",".join(["?"] * len(part))
            c.execute(f"SELECT issue_number, stage, parent_issue_id, is_subtask_mode "
                      f"FROM issue WHERE repo_key=? AND issue_number IN ({ph})",
                      (repo_key, *part))
            for num, stage, parent, sub in (c.fetchall() or []):
                out.setdefault(str(num), (stage or "", parent or "", sub or 0))
    return out


def tasks_created_at_by_repos(repo_keys, after_iso: str, after_space: str) -> dict:
    """批量取若干仓 created_at 晚于阈值的任务：``{(repo_key, issue_id, agent_type): [created_at]}``。

    L2（下游任务存在性）只需「同键下是否存在 created_at > 本任务 completed_at」的
    行。agent_tasks 的 repo_key/issue_id/agent_type 均无可用索引（实测逐条查询
    type=ALL 扫 13 万行、85ms/次；候选涉及几十个仓 → 单轮 5s+），故改为一次
    跨仓全表扫（``repo_key IN (...)``），轮内只付一次扫描成本。
    ``agent_tasks.created_at`` 混有两种存量格式（``YYYY-MM-DD HH:MM:SS`` 与
    ``YYYY-MM-DDTHH:MM:SS.ffffff+00:00``）：同格式字符串比较成立，跨格式只可能
    少取该行——故阈值取双格式并集（安全超集），精确比较由调用方按解析后的
    datetime 完成，判定语义不变。
    """
    out: dict = {}
    keys = [str(r) for r in (repo_keys or []) if str(r)]
    if not keys:
        return out
    with _any_cursor() as c:
        for i in range(0, len(keys), 500):
            part = keys[i:i + 500]
            ph = ",".join(["?"] * len(part))
            c.execute("SELECT repo_key, issue_id, agent_type, created_at FROM agent_tasks "
                      f"WHERE repo_key IN ({ph}) AND (created_at > ? OR created_at > ?)",
                      (*part, after_iso, after_space))
            for rk, iid, agent, created in (c.fetchall() or []):
                out.setdefault((str(rk or ""), str(iid or ""), str(agent or "")),
                               []).append(created)
    return out



def _dash_where(repo_keys=None, org_id=None, prefix: str = "WHERE 1=1") -> tuple[str, list]:
    """看板通用过滤：(SQL 片段, 参数)。repo_keys 走 IN，org_id 非空时加等值。"""
    parts = [prefix]
    params: list = []
    keys = [str(k) for k in (repo_keys or []) if k]
    if keys:
        parts.append(f"AND repo_key IN ({','.join(['?'] * len(keys))})")
        params += keys
    if org_id:
        parts.append("AND org_id=?")
        params.append(org_id)
    return " ".join(parts), params


def dashboard_task_status_counts(repo_keys=None, org_id=None) -> list[tuple]:
    """任务状态分布 [(status, count)]。"""
    where, params = _dash_where(repo_keys, org_id)
    with _any_cursor() as c:
        c.execute(f"SELECT status, COUNT(*) FROM agent_tasks {where} GROUP BY status", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_issue_latest_status_counts(repo_keys=None, org_id=None) -> list[tuple]:
    """按 issue 最新任务状态聚合 [(status, count)]（一 issue 一任务口径）。"""
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE issue_id IS NOT NULL AND issue_id <> ''")
    with _any_cursor() as c:
        c.execute(
            "SELECT t.status, COUNT(*) FROM ("
            "SELECT issue_id, MAX(id) AS max_id FROM agent_tasks "
            f"{where} GROUP BY issue_id"
            ") latest JOIN agent_tasks t ON t.id = latest.max_id GROUP BY t.status", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_stuck_tasks(cutoff_iso: str, repo_keys=None, org_id=None,
                          limit: int = 100) -> list[tuple]:
    """running 且 started_at 早于阈值的任务（按 started_at 升序取前 N）。"""
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE status='running' AND started_at IS NOT NULL "
                                       "AND started_at < ?")
    with _any_cursor() as c:
        c.execute(
            "SELECT id, agent_type, runtime_id, started_at, repo_key, issue_id, event_seq "
            f"FROM agent_tasks {where} ORDER BY started_at ASC LIMIT {int(limit)}",
            [cutoff_iso] + params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_failed_tasks(repo_keys=None, org_id=None) -> list[tuple]:
    """失败/阻塞任务明细（按 completed_at 倒序，调用方自行截断）。

    Issue #6026：blocked（需人工处理）与 failed 同为失败终态，看板任务表/错误码聚合
    必须同时可见，否则「评论被账号安全策略拦截」的任务在统计里凭空消失。
    """
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE status IN ('failed','blocked')")
    with _any_cursor() as c:
        c.execute(
            "SELECT id, agent_type, runtime_id, started_at, completed_at, repo_key, issue_id, "
            "event_seq, result_text, exit_code, errors, "
            "(SELECT e.failure_info FROM events e WHERE e.seq = agent_tasks.event_seq) AS failure_info "
            f"FROM agent_tasks {where} ORDER BY completed_at DESC", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_task_by_source(repo_keys=None, org_id=None) -> list[tuple]:
    """未终结任务按来源分组 [(agent_type, status, count)]。"""
    where, params = _dash_where(repo_keys, org_id,
                                prefix="WHERE status IN ('queued','dispatched','running')")
    with _any_cursor() as c:
        c.execute(f"SELECT agent_type, status, COUNT(*) FROM agent_tasks {where} "
                  "GROUP BY agent_type, status", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_today_status_counts(day_prefix: str, repo_keys=None, org_id=None) -> list[tuple]:
    """今日创建任务的状态分布（created_at ISO 日期前缀匹配）。"""
    where, params = _dash_where(repo_keys, org_id, prefix="WHERE created_at LIKE ?")
    with _any_cursor() as c:
        c.execute(f"SELECT status, COUNT(*) FROM agent_tasks {where} GROUP BY status",
                  [day_prefix + "%"] + params)
        return [tuple(r) for r in (c.fetchall() or [])]


_DASH_WORKER_COLS = (
    "SELECT id, name, device_name, status, last_seen_at, last_ip, cpu_percent, memory_percent, "
    "disk_percent, tmp_percent, bandwidth_percent, bandwidth_mbps, load_avg, owner_name, spec "
    "FROM runtime_credentials WHERE status != 'revoked' "
    "AND last_seen_at IS NOT NULL AND last_seen_at >= ?")


def _personal_visibility_clause(uname: str, repo: str = "", *, scope_col: str,
                                owner_col: str, repo_col: str,
                                local_col: str = "") -> tuple[str, list]:
    """个人空间下的凭据可见性 SQL：global + 本人 user +（可选）当前仓库 repo。"""
    parts = []
    params: list = []
    if local_col:
        parts.append(f"COALESCE({local_col}, 0)=0")
    parts.append(f"{scope_col}='global'")
    parts.append(f"({scope_col}='user' AND {owner_col}=?)")
    params.append(uname)
    if repo:
        from src.kernel.repo_key import repo_key_candidates
        base = repo.split(":", 1)[1] if ":" in repo else repo
        cands = repo_key_candidates(base)
        ph = ",".join("?" * len(cands))
        parts.append(f"{repo_col} IN ({ph})")
        params.extend(cands)
    return " OR ".join(parts), params


def dashboard_worker_rows(stale_cutoff: str, org_id=None, uname: str = "",
                          repo_key: str = "", repo: str = "") -> list[tuple]:
    """看板 worker 行（三种可见性口径：组织隔离 / 仓库级 / 个人组织全局）。"""
    with _any_cursor() as c:
        if org_id:
            c.execute(_DASH_WORKER_COLS + " AND org_id=? ORDER BY id", (stale_cutoff, org_id))
        else:
            # repo_key 在库里存的是带平台前缀的键（gitcode:owner/repo），
            # 而 UI/URL 传的是裸 owner/repo；按候选集比对（仓库级看板另加当前仓库）。
            clause, vis_params = _personal_visibility_clause(
                uname, repo, scope_col="scope", owner_col="owner_name", repo_col="repo_key")
            c.execute(_DASH_WORKER_COLS + f" AND ({clause}) ORDER BY id",
                      [stale_cutoff, *vis_params])
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_local_runtimes(org_id=None) -> list[tuple]:
    """本机直连引擎（credential_id=0）行。

    Issue #5294：开关开启后返回空集——驾驶舱据此既不展示本机引擎在线态，
    也不追加「本机直连」设备卡片（消除本机引擎恒在线/失联的自相矛盾数据）。
    """
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    if disable_recognize_local_engine():
        return []
    sql = ("SELECT ar.id, ar.name, ar.status, ar.last_seen_at, ar.host_name, "
           "ar.healthy, ar.busy_slots, ar.max_concurrent FROM agent_runtimes ar "
           "WHERE ar.credential_id = 0")
    params: list = []
    if org_id:
        sql += " AND ar.org_id=?"
        params.append(org_id)
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_running_counts(org_id=None) -> list[tuple]:
    """每个引擎当前 running 任务数 [(runtime_id, count)]。"""
    sql = "SELECT runtime_id, COUNT(*) FROM agent_tasks WHERE status='running'"
    params: list = []
    if org_id:
        sql += " AND org_id=?"
        params.append(org_id)
    sql += " GROUP BY runtime_id"
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_avg_durations(org_id=None) -> list[tuple]:
    """每个引擎已完成任务的平均耗时（秒）；sqlite 用 strftime，MySQL 回落 TIMESTAMPDIFF。"""
    where = "WHERE status IN ('completed','failed') AND runtime_id > 0"
    params: list = []
    if org_id:
        where += " AND org_id=?"
        params.append(org_id)
    with _any_cursor() as c:
        try:
            c.execute(
                "SELECT runtime_id, AVG(CASE WHEN completed_at IS NOT NULL AND started_at IS NOT NULL "
                "THEN (strftime('%s', completed_at) - strftime('%s', started_at)) ELSE NULL END) "
                f"AS avg_sec FROM agent_tasks {where} GROUP BY runtime_id", params)
            return [tuple(r) for r in (c.fetchall() or [])]
        except Exception:  # noqa: BLE001 - MySQL 方言回落
            c.execute(
                "SELECT runtime_id, AVG(TIMESTAMPDIFF(SECOND, started_at, completed_at)) AS avg_sec "
                f"FROM agent_tasks {where} AND started_at IS NOT NULL AND completed_at IS NOT NULL "
                "GROUP BY runtime_id", params)
            return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_runtime_rows(org_id=None, uname=None, repo="") -> list[tuple]:
    """引擎行 + 绑定凭据（LEFT JOIN runtime_credentials，含探测字段与 org_id）。

    末列 `installed`（Issue #4228）：本机直连引擎的可用性判据以
    ``installed && healthy`` 表达（见 ``engine_health_ok``），面板汇总与明细
    同源派生需要该列；远端行该列无意义，取值不参与远端判定。

    其后的 `probe_reason`（Issue #6758）：最近一次探活失败分类，由心跳落库；
    本机直连引擎的探活结果走内存，该列对其无意义。
    """
    sql = ("SELECT ar.id, ar.name, ar.credential_id, ar.status, ar.last_seen_at, ar.provider, "
           "ar.healthy, ar.busy_slots, ar.max_concurrent, ar.version, rc.name AS rc_name, "
           "rc.device_name, rc.status AS cred_status, rc.id AS cred_pk, ar.host_name, "
           "ar.probe_status, ar.probe_latency, ar.probe_last, ar.probe_error, ar.org_id, "
           "ar.installed, ar.probe_reason "
           "FROM agent_runtimes ar LEFT JOIN runtime_credentials rc ON ar.credential_id = rc.id")
    params: list = []
    if org_id:
        sql += " WHERE ar.org_id=?"
        params.append(org_id)
    elif uname is not None:
        clause, params = _personal_visibility_clause(
            uname, repo, scope_col="rc.scope", owner_col="rc.owner_name",
            repo_col="rc.repo_key", local_col="ar.credential_id")
        sql += f" WHERE ({clause})"
    sql += " ORDER BY ar.id"
    with _any_cursor() as c:
        c.execute(sql, params)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_credential_scope_owner(cred_id) -> tuple | None:
    """凭据的 (scope, owner_name)。"""
    return read_one_any("runtime_credentials_scope_owner", (cred_id,))


def dashboard_credential_name_device(cred_id) -> tuple | None:
    """凭据的 (name, device_name)。"""
    return read_one_any("runtime_credentials_name_device", (cred_id,))


def dashboard_issue_contrib(repo_keys) -> list[tuple]:
    """需求协作统计 [(creator, assignee, user_id, count, completed)]（issue 单表，非子任务）。"""
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT COALESCE(NULLIF(created_by,''), '') AS creator, "
            "COALESCE(assignee,'') AS assignee, COALESCE(user_id,0), COUNT(*), "
            f"SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) FROM issue "
            f"WHERE repo_key IN ({ph}) AND is_subtask_mode=0 "
            "GROUP BY creator, assignee, COALESCE(user_id,0)", keys)
        return [tuple(r) for r in (c.fetchall() or [])]


def dashboard_task_issue_rows(task_ids, chunk: int = 500) -> list[tuple]:
    """token 归属链回链：[(task_id, created_by, assignee, user_id, is_subtask_mode, issue_id)]。

    agent_tasks ⋈ issue（都在本域），分块避免 SQLite 变量上限。
    """
    ids = [t for t in (task_ids or []) if t]
    out: list[tuple] = []
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        ph = ",".join(["?"] * len(part))
        with _any_cursor() as c:
            c.execute(
                "SELECT t.id, i.created_by, i.assignee, COALESCE(i.user_id, 0), "
                "i.is_subtask_mode, i.id FROM agent_tasks t LEFT JOIN issue i "
                "ON i.repo_key = t.repo_key AND i.issue_number = "
                f"CAST(SUBSTR(t.issue_id, 2) AS INTEGER) WHERE t.id IN ({ph})", part)
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out



def agent_session_row(repo_keys, agent_type: str, token_field: str) -> tuple | None:
    """按仓库集合取某类 Agent 的会话行（token 列按 provider 能力位动态选）。

    动态列名只接受 `^[a-z_]+$`（与 managed_repos 补列同一道校验），列序固定：
    id, runtime_id, skill, skill_id, <token>, runtime_session_id, status,
    last_active_at, enable, subscribe_events。
    """
    import re as _re

    if not _re.match(r"^[a-z_]+$", token_field or ""):
        raise ValueError(f"invalid session token field: {token_field!r}")
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return None
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(
            "SELECT id, runtime_id, skill, skill_id, " + token_field + ", runtime_session_id, "
            "status, last_active_at, enable, subscribe_events FROM devops_agent_session "
            f"WHERE repo_key IN ({ph}) AND agent_type=?", (*keys, agent_type))
        return c.fetchone()


def event_status_counts(repo_keys, agent_type: str) -> list[tuple]:
    """某类 Agent 在仓库集合内的事件状态分布 [(bucket, count)]。

    失败/挂起回执以 ``runtime_blocked`` + ``status=completed`` 写入，自身状态只表示
    留痕记录完成，不是一次执行结果。它们归入非执行桶 ``receipt``：状态卡只映射五个
    执行状态，``receipt`` 不进卡，但仍是事件行，计入原始总数。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return []
    ph = ",".join(["?"] * len(keys))
    with _any_cursor() as c:
        c.execute(f"SELECT CASE WHEN event_type='runtime_blocked' AND status='completed' "
                  "THEN 'receipt' ELSE status END AS bucket, COUNT(*) "
                  f"FROM events WHERE repo_key IN ({ph}) AND agent_type=? GROUP BY bucket",
                  (*keys, agent_type))
        return [tuple(r) for r in (c.fetchall() or [])]


_EVENT_SEARCH_COLS = (
    "seq, event_type, title, actor, summary, status, created_at, runtime, "
    "skill, exit_code, duration, started_at, completed_at, issue_id, repo_key")


def events_search(repo_keys, agent_type: str, keyword: str = "", page: int = 1,
                  page_size: int = 10) -> tuple[int, list[tuple]]:
    """事件历史搜索（keyword 命中 seq/issue_id/event_type/title/summary/actor）。

    返回 (total, rows)。LIKE 条件在 owner 域构造，调用方只给关键词。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return 0, []
    ph = ",".join(["?"] * len(keys))
    where = [f"repo_key IN ({ph})", "agent_type=?"]
    params: list = list(keys) + [agent_type]
    if keyword:
        kw = f"%{keyword}%"
        where.append("(CAST(seq AS CHAR) LIKE ? OR issue_id LIKE ? OR event_type LIKE ? "
                     "OR title LIKE ? OR summary LIKE ? OR actor LIKE ?)")
        params += [kw] * 6
    where_sql = " AND ".join(where)
    offset = max(0, (int(page) - 1) * int(page_size))
    with _any_cursor() as c:
        c.execute(f"SELECT COUNT(*) FROM events WHERE {where_sql}", params)
        total = int((c.fetchone() or [0])[0] or 0)
        c.execute(f"SELECT {_EVENT_SEARCH_COLS} FROM events WHERE {where_sql} "
                  "ORDER BY seq DESC LIMIT ? OFFSET ?", params + [int(page_size), offset])
        return total, [tuple(r) for r in (c.fetchall() or [])]


def attach_event_trace_origins(events) -> None:
    """Agent 事件列表回执装配入口（mgmt 路由不得再自取 runtime 域句柄）。

    mgmt 的 agents.py 原来自己 `db_pair("runtime")` 拿跨域 db+锁再调
    ``pipeline_status.attach_trace_origins_for``，属跨域直查 events 表（A11）。
    现在由本域入口自持 `_any_cursor` 读通道（单库拓扑=进程库+db_lock，
    三库拓扑=runtime 域连接，免全局锁），mgmt 只递字典列表。
    本函数不吞异常：调用方决定展示级降级（ImportError 须显式失败，不静默跳过
    回执装配——失败回执显示成功是 CS3-01 的根因）。
    """
    from src.domains.runtime.pipeline_status import attach_trace_origins_for
    attach_trace_origins_for(None, None, events, reader=_any_cursor)


def event_seq_page(repo_keys, agent_type: str, seq: int, keyword: str = "",
                   page_size: int = 10) -> "int | None":
    """目标事件在事件历史（seq 倒序）中的页码；不在过滤结果内返回 None。

    与 events_search 使用同一 repo_key/agent_type/keyword 过滤口径，供 Agent
    详情按 seq 深链定位时计算 page（Issue #5394）。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if not keys:
        return None
    try:
        seq = int(seq)
        page_size = int(page_size or 10)
    except (TypeError, ValueError):
        return None
    if seq <= 0 or page_size <= 0:
        return None
    ph = ",".join(["?"] * len(keys))
    where = [f"repo_key IN ({ph})", "agent_type=?"]
    params: list = list(keys) + [agent_type]
    if keyword:
        kw = f"%{keyword}%"
        where.append("(CAST(seq AS CHAR) LIKE ? OR issue_id LIKE ? OR event_type LIKE ? "
                     "OR title LIKE ? OR summary LIKE ? OR actor LIKE ?)")
        params += [kw] * 6
    where_sql = " AND ".join(where)
    with _any_cursor() as c:
        c.execute(f"SELECT 1 FROM events WHERE {where_sql} AND seq=? LIMIT 1",
                  params + [seq])
        if not c.fetchone():
            return None
        c.execute(f"SELECT COUNT(*) FROM events WHERE {where_sql} AND seq>?",
                  params + [seq])
        rank = int((c.fetchone() or [0])[0] or 0)
    return rank // page_size + 1


def events_search_global(keyword: str) -> list[tuple]:
    """全局事件搜索候选行（5 列：seq, repo_key, event_type, title, status）。

    `keyword` 命中 title / event_type / repo_key（两侧 LOWER，`%…%` 在本域拼，
    调用方不构造 SQL 片段）；seq 倒序取**前 10 行**。不按仓库过滤 —— 原调用点
    在 Python 里再筛「用户可见仓库」，且 LIMIT 先于筛选生效，所以权限判定留在
    调用方（口径与原实现一致，不把 LIMIT 语义改宽）。
    """
    kw = f"%{str(keyword or '').lower()}%"
    return [tuple(r) for r in read_all_any("events_search_global", (kw, kw, kw))]


def agent_types_search_global(keyword: str) -> list[tuple]:
    """全局智能体类型搜索（3 列：agent_type, display_name, icon）。

    `keyword` 命中 agent_type / display_name（两侧 LOWER，`%…%` 在本域拼）。
    与原 SQL 同口径：不过滤 `enable`、不排序、不限行。
    """
    kw = f"%{str(keyword or '').lower()}%"
    return [tuple(r) for r in read_all_any("agent_type_search_global", (kw, kw))]


def vod_conversations_delete(agent_session_ids=None) -> int:
    """按会话 id 清 VOD 会话行（可批量）。"""
    ids = [str(i) for i in (agent_session_ids or []) if i]
    if not ids:
        return 0
    ph = ",".join(["?"] * len(ids))
    with _any_cursor(write=True) as c:
        cur = c.execute(f"DELETE FROM vod_conversations WHERE agent_session_id IN ({ph})", ids)
        return int(getattr(cur, "rowcount", 0) or 0)


def vod_conversations_delete_by_repo(repo_key: str) -> int:
    """清某仓库所有 VOD 会话行（按该仓库的 vod 会话子查询，两表都在本域）。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "DELETE FROM vod_conversations WHERE agent_session_id IN "
            "(SELECT id FROM devops_agent_session WHERE repo_key=? AND agent_type='vod')",
            (repo_key,))
        return int(getattr(cur, "rowcount", 0) or 0)


def skill_id_by_name_scope(name: str, scope: str, owners=None) -> int:
    """同名技能的 id（scope 精确；owners 非空时限定 owner 集合，回退 0）。"""
    if not name or not scope:
        return 0
    _owners = [str(o) for o in (owners or []) if o]
    with _any_cursor() as c:
        if _owners:
            ph = ",".join(["?"] * len(_owners))
            c.execute(f"SELECT id FROM skill WHERE skill_name=? AND scope=? "
                      f"AND owner_id IN ({ph}) AND is_active=1 LIMIT 1",
                      (name, scope, *_owners))
        else:
            c.execute("SELECT id FROM skill WHERE skill_name=? AND scope=? AND is_active=1 LIMIT 1",
                      (name, scope))
        row = c.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def scene_detach_log_rebound(scene_row_id, node_tag: str, rebound_at: str) -> int:
    """把场景解绑提示标记为已回绑（仅未标记的行）。"""
    with _any_cursor(write=True) as c:
        cur = c.execute(
            "UPDATE scene_engine_detach_log SET rebound_at=? WHERE scene_row_id=? AND node_tag=? "
            "AND (rebound_at='' OR rebound_at IS NULL)", (rebound_at, scene_row_id, node_tag))
        return int(getattr(cur, "rowcount", 0) or 0)


# ---------- 技能页（mgmt/routes/skills.py）查询原语 ----------
#
# skill 归运行域，列表/统计的可见性口径（scope 组合、owner、仓库、组织）跟随表一起放这里；
# 调用方用结构化参数表达「看谁的范围」，不再拼 WHERE 片段。

_SKILL_LIST_COLS = (
    "id, skill_name, display_name, description, agent_type, scope, owner_id, "
    "is_featured, like_count, sub_scene, category_id, cat_l1_id, cat_l2_id, tags, summary")


def _skill_scope_conditions(scope=None, user_id="", repo_key="", org_id="") -> tuple[list, list]:
    """可见范围条件（与原 mgmt 侧分支逐条对应）。"""
    conds: list = ["is_active=1"]
    params: list = []
    if scope == "all":
        pass
    elif scope == "official":
        conds.append("scope='official'")
    elif scope == "repo":
        conds.append("scope='repo'")
        conds.append("owner_id=?")
        params.append(repo_key)
    elif scope == "user":
        conds.append("scope='user'")
        conds.append("owner_id=?")
        params.append(str(user_id))
    elif repo_key:
        conds.append("(scope='official' OR (scope='user' AND owner_id=?) "
                     "OR (scope='repo' AND owner_id=?))")
        params.extend([str(user_id), repo_key])
    else:
        conds.append("(scope='official' OR (scope='user' AND owner_id=?))")
        params.append(str(user_id))
    # 组织隔离：official 对全组织可见；repo/user 的可见性靠 owner，不追加 org_id。
    # 哨兵值：'' 与 '0' 都表示「不归属任何组织」（官方技能存的是 '0'，旧数据还有 NULL），
    # 三者都必须视为全局可见 —— 只认 '' 会把 73 条官方技能对已归属组织的用户全部过滤掉
    # （列表接口返回 total=0，前端显示「无技能」）。
    if org_id and scope not in ("repo", "user"):
        conds.append("(COALESCE(org_id,'') IN ('', '0') OR org_id=?)")
        params.append(org_id)
    return conds, params


def skill_search(scope=None, user_id="", repo_key="", org_id="", q: str = "",
                 agent_type: str = "", category_id: int = 0, sort: str = "",
                 page: int = 1, page_size: int = 0, cat_l1_id: int = 0,
                 cat_l2_id: int = 0) -> tuple[int, list[tuple]]:
    """技能列表查询：返回 (total, rows)。page_size<=0 表示不分页（total 为 0）。"""
    conds, params = _skill_scope_conditions(scope, user_id, repo_key, org_id)
    kw = (q or "").strip()
    if kw:
        like = f"%{kw}%"
        conds.append("(skill_name LIKE ? OR display_name LIKE ? OR description LIKE ?)")
        params.extend([like, like, like])
    at = (agent_type or "").strip()
    if at:
        conds.append("agent_type=?")
        params.append(at)
    if category_id and int(category_id) > 0:
        conds.append("category_id=?")
        params.append(int(category_id))
    if cat_l1_id and int(cat_l1_id) > 0:
        conds.append("cat_l1_id=?")
        params.append(int(cat_l1_id))
    if cat_l2_id and int(cat_l2_id) > 0:
        conds.append("cat_l2_id=?")
        params.append(int(cat_l2_id))

    where_sql = " WHERE " + " AND ".join(conds)
    order_by = ("ORDER BY updated_at DESC" if sort == "latest"
                else "ORDER BY like_count DESC" if sort == "hot"
                else "ORDER BY agent_type, skill_name")
    with _any_cursor() as c:
        if page_size and int(page_size) > 0:
            c.execute(f"SELECT COUNT(*) FROM skill{where_sql}", params)
            total = int((c.fetchone() or [0])[0] or 0)
            offset = max(0, (int(page) - 1) * int(page_size))
            c.execute(f"SELECT {_SKILL_LIST_COLS} FROM skill{where_sql} {order_by} "
                      f"LIMIT {int(page_size)} OFFSET {offset}", params)
            return total, [tuple(r) for r in (c.fetchall() or [])]
        c.execute(f"SELECT {_SKILL_LIST_COLS} FROM skill{where_sql} {order_by}", params)
        return 0, [tuple(r) for r in (c.fetchall() or [])]


def skill_created_by_map(skill_ids) -> dict[int, str]:
    """批量取技能上传者 id（Issue #4018：list 读授权标注用，避免逐行 N+1）。

    与具名查询 `skill_created_by` 同口径（is_active=1）；缺失/非法 id 静默略过，
    调用方按「未命中」处理即可（授权判定回落到其余白名单档）。
    """
    ids = [int(i) for i in (skill_ids or [])]
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    with _any_cursor() as c:
        c.execute(f"SELECT id, created_by FROM skill WHERE is_active=1 AND id IN ({placeholders})",
                  ids)
        return {int(r[0]): (r[1] or "") for r in (c.fetchall() or [])}


def skill_agent_counts(scope=None, user_id="", repo_key="", org_id="") -> list[tuple]:
    """按 agent_type 的技能计数（顺序固定 vod/issue/coding/qa/sre/chat/其它）。"""
    conds, params = _skill_scope_conditions(scope, user_id, repo_key, org_id)
    where_sql = " WHERE " + " AND ".join(conds)
    with _any_cursor() as c:
        c.execute(
            f"SELECT agent_type, COUNT(*) FROM skill{where_sql} GROUP BY agent_type ORDER BY "
            "CASE agent_type WHEN 'vod' THEN 1 WHEN 'issue' THEN 2 WHEN 'coding' THEN 3 "
            "WHEN 'qa' THEN 4 WHEN 'sre' THEN 5 WHEN 'chat' THEN 6 ELSE 99 END", params)
        return [tuple(r) for r in (c.fetchall() or [])]


def skill_download_row(skill_id, user_id="", repo_key: str = "") -> tuple | None:
    """下载/详情用的技能行 (id, skill_path, scope, owner_id, skill_name)，含可见性校验。"""
    with _any_cursor() as c:
        if repo_key:
            c.execute(
                "SELECT id, skill_path, scope, owner_id, skill_name FROM skill WHERE id=? "
                "AND is_active=1 AND (scope='official' OR (scope='user' AND owner_id=?) "
                "OR (scope='repo' AND owner_id=?))",
                (int(skill_id), str(user_id), repo_key))
        else:
            c.execute(
                "SELECT id, skill_path, scope, owner_id, skill_name FROM skill WHERE id=? "
                "AND is_active=1 AND (scope='official' OR (scope='user' AND owner_id=?) "
                "OR scope='repo')", (int(skill_id), str(user_id)))
        return c.fetchone()


def skill_repo_id_by_name(name: str, owner_id: str) -> int:
    """repo scope 同名技能 id（不存在返回 0）。"""
    with _any_cursor() as c:
        c.execute("SELECT id FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? "
                  "AND is_active=1 LIMIT 1", (name, owner_id))
        row = c.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def skill_repo_count_by_name(name: str, owner_id: str) -> int:
    """repo scope 同名技能条数（用于「已存在」判定）。"""
    with _any_cursor() as c:
        c.execute("SELECT COUNT(*) FROM skill WHERE skill_name=? AND scope='repo' AND owner_id=? "
                  "AND is_active=1", (name, owner_id))
        return int((c.fetchone() or [0])[0] or 0)


def skill_delete_by_id(skill_id) -> int:
    """物理删除技能行（按 id；软删由 is_active 控制，此处与原实现一致）。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("DELETE FROM skill WHERE id=?", (int(skill_id),))
        return int(getattr(cur, "rowcount", 0) or 0)


def skill_exists_active(skill_id) -> bool:
    """技能是否存在且未停用。"""
    return read_one_any("skill_exists_active", (int(skill_id),)) is not None


# 按域拆成两段（mgmt 段在 mgmt public）。两段都是「删旧留新」语义，重复执行即幂等，
# 第二段失败时第一段已提交 —— 调用方重试即可收敛。

REPO_KEY_TABLES = (
    "issue", "issue_state", "issue_agent_session", "events", "event_skipped",
    "event_thread", "agent_tasks", "chat_conversations", "chat_agent_session",
    "devops_agent_session", "repo_im_group_binding",
)


def _rt_existing_tables(c) -> set:
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except Exception:
        try:
            return {list(r)[-1] for r in c.execute("SHOW TABLES")}
        except Exception:
            return set()


def _rt_has_repo_key(c, table: str) -> bool:
    try:
        return "repo_key" in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    except Exception:
        return False


def _rt_unique_repo_key(c, table: str) -> bool:
    try:
        for ci in c.execute(f"PRAGMA table_info({table})"):
            if ci[5] == 1 and ci[1] == "repo_key":
                return True
        for idx in c.execute(f"PRAGMA index_list({table})"):
            if idx[2] == 1:
                cols = [x[2] for x in c.execute(f"PRAGMA index_info({idx[1]})")]
                if cols and cols[0] == "repo_key":
                    return True
    except Exception as exc:  # noqa: BLE001 - 探测失败按「无唯一约束」处理（两个分支都要能跑）
        log.debug(f"unique-repo-key probe skipped for {table}: {exc}")
    return False


def migrate_repo_key_runtime(old_keys, new: str) -> dict[str, int]:
    """同一事务内改写本域的 repo_key 关联数据；返回 {表名: 改写行数, "skill"/"meta": 行数}。"""
    keys = [str(k) for k in (old_keys or []) if k]
    out: dict[str, int] = {}
    if not keys:
        return out
    ph = ",".join(["?"] * len(keys))
    with _any_tx() as c:
        existing = _rt_existing_tables(c)
        # 1) repo_key 列跟随（UNIQUE(repo_key) 冲突时删源行，保留目标行）
        for tbl in REPO_KEY_TABLES:
            if tbl not in existing or not _rt_has_repo_key(c, tbl):
                continue
            n = 0
            if _rt_unique_repo_key(c, tbl):
                c.execute(f"SELECT repo_key FROM {tbl} WHERE repo_key IN ({ph})", keys)
                for (rk,) in (c.fetchall() or []):
                    if c.execute(f"SELECT 1 FROM {tbl} WHERE repo_key=? LIMIT 1", (new,)).fetchone():
                        cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key=?", (rk,))
                    else:
                        cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key=?", (new, rk))
                    n += int(getattr(cur, "rowcount", 0) or 0)
            else:
                cur = c.execute(f"UPDATE {tbl} SET repo_key=? WHERE repo_key IN ({ph})",
                                [new] + keys)
                n = int(getattr(cur, "rowcount", 0) or 0)
            if n:
                out[tbl] = n

        if "skill" in existing:
            n = 0
            c.execute(f"SELECT id, skill_name FROM skill WHERE scope='repo' AND owner_id IN ({ph})",
                      keys)
            for sid, skill_name in (c.fetchall() or []):
                conflict = c.execute(
                    "SELECT 1 FROM skill WHERE scope='repo' AND owner_id=? AND skill_name=? LIMIT 1",
                    (new, skill_name)).fetchone()
                if conflict:
                    cur = c.execute("DELETE FROM skill WHERE id=?", (sid,))
                else:
                    cur = c.execute("UPDATE skill SET owner_id=? WHERE id=?", (new, sid))
                n += int(getattr(cur, "rowcount", 0) or 0)
            if n:
                out["skill"] = n

        if "meta" in existing:
            n = 0
            for prefix in ("onboarded:", "cleanup_pending:"):
                for old in keys:
                    old_k, new_k = f"{prefix}{old}", f"{prefix}{new}"
                    if c.execute("SELECT 1 FROM meta WHERE `key`=? LIMIT 1", (new_k,)).fetchone():
                        cur = c.execute("DELETE FROM meta WHERE `key`=?", (old_k,))
                    else:
                        cur = c.execute("UPDATE meta SET `key`=? WHERE `key`=?", (new_k, old_k))
                    n += int(getattr(cur, "rowcount", 0) or 0)
            if n:
                out["meta"] = n
    return out


# ---------- 仓库级联清理（runtime 段） ----------
#
# 仓库删除时的级联清理：子表先删（无 repo_key 列，经父表 id 关联）、再直删本域 repo_key 表、
# 再删 repo scope 技能与 onboarded 幂等键。全部在本域一个事务内完成（跨库无法同事务）。

def purge_repo_rows(keys, dry_run: bool = False) -> dict[str, int]:
    """删除/统计仓库在 runtime 域的数据；返回 {表名或子表标签: 行数}。"""
    _keys = [str(k) for k in (keys or []) if k]
    stats: dict[str, int] = {}
    if not _keys:
        return stats
    ph = ",".join(["?"] * len(_keys))
    with _any_tx() as c:
        existing = _rt_existing_tables(c)
        if dry_run:
            for tbl in REPO_KEY_TABLES:
                if tbl in existing:
                    c.execute(f"SELECT COUNT(*) FROM {tbl} WHERE repo_key IN ({ph})", _keys)
                    stats[tbl] = int((c.fetchone() or [0])[0] or 0)
            return stats

        if "agent_tasks" in existing and "task_messages" in existing:
            c.execute(f"SELECT id FROM agent_tasks WHERE repo_key IN ({ph})", _keys)
            ids = [r[0] for r in (c.fetchall() or [])]
            if ids:
                _p = ",".join(["?"] * len(ids))
                cur = c.execute(f"DELETE FROM task_messages WHERE task_id IN ({_p})", ids)
                stats["task_messages"] = int(getattr(cur, "rowcount", 0) or 0)
        if "devops_agent_session" in existing and "vod_conversations" in existing:
            cur = c.execute(
                "DELETE FROM vod_conversations WHERE agent_session_id IN "
                f"(SELECT id FROM devops_agent_session WHERE repo_key IN ({ph}))", _keys)
            stats["vod_conversations"] = int(getattr(cur, "rowcount", 0) or 0)
        if "chat_conversations" in existing and "chat_messages" in existing:
            c.execute(f"SELECT id FROM chat_conversations WHERE repo_key IN ({ph})", _keys)
            ids = [r[0] for r in (c.fetchall() or [])]
            if ids:
                _p = ",".join(["?"] * len(ids))
                cur = c.execute(f"DELETE FROM chat_messages WHERE conversation_id IN ({_p})", ids)
                stats["chat_messages"] = int(getattr(cur, "rowcount", 0) or 0)

        for tbl in REPO_KEY_TABLES:
            if tbl not in existing:
                continue
            cur = c.execute(f"DELETE FROM {tbl} WHERE repo_key IN ({ph})", _keys)
            stats[tbl] = int(getattr(cur, "rowcount", 0) or 0)

        if "skill" in existing:
            cur = c.execute(f"DELETE FROM skill WHERE scope='repo' AND owner_id IN ({ph})", _keys)
            stats["skill"] = int(getattr(cur, "rowcount", 0) or 0)

        # 4) onboarding 幂等标记（重建同名仓库应重新引导）
        if "meta" in existing:
            ob_keys = [f"onboarded:{k}" for k in _keys]
            _p = ",".join(["?"] * len(ob_keys))
            cur = c.execute(f"DELETE FROM meta WHERE `key` IN ({_p})", ob_keys)
            stats["meta_onboarded"] = int(getattr(cur, "rowcount", 0) or 0)
    return stats


def meta_set(key: str, value: str) -> int:
    """写入 meta 键（INSERT OR REPLACE 语义，幂等）。"""
    with _any_cursor(write=True) as c:
        cur = c.execute("INSERT OR REPLACE INTO meta (`key`, value) VALUES (?, ?)", (key, value))
        return int(getattr(cur, "rowcount", 0) or 0)


def meta_delete_keys(keys) -> int:
    """删除给定 meta 键；返回删除行数。"""
    _keys = [str(k) for k in (keys or []) if k]
    if not _keys:
        return 0
    ph = ",".join(["?"] * len(_keys))
    with _any_cursor(write=True) as c:
        cur = c.execute(f"DELETE FROM meta WHERE `key` IN ({ph})", _keys)
        return int(getattr(cur, "rowcount", 0) or 0)


def meta_keys_like(prefix: str) -> list[str]:
    """按前缀取 meta 键（`LIKE 'prefix%'`）。"""
    with _any_cursor() as c:
        c.execute("SELECT `key` FROM meta WHERE `key` LIKE ?", (f"{prefix}%",))
        return [r[0] for r in (c.fetchall() or [])]


# ---------- 告警求值聚合（insight/observability/alerts 只读；SQL 留本域） ----------

def alerts_task_inflight(stuck_bound: str) -> list[tuple]:
    """按仓库的排队数 + 卡住数 [(repo_key, queued, stuck)]。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key,"
            " SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN status IN ('dispatched','running')"
            "          AND started_at IS NOT NULL AND started_at != '' AND started_at < ?"
            "     THEN 1 ELSE 0 END)"
            " FROM agent_tasks WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND (status='queued' OR status IN ('dispatched','running'))"
            " GROUP BY repo_key", (stuck_bound,))
        return [tuple(r) for r in (c.fetchall() or [])]


def alerts_task_waiting_claim(wait_cutoff: str, no_session_cutoff: str = "") -> list[tuple]:
    """Issue #4471：按仓库统计「已派发/排队但未认领」及「已认领未建会话」超阈值任务数。

    判定与 sweeper（``waiting_claim.sweep_waiting_claim_once``）**同一把尺子**，
    避免告警侧单凭 ``created_at`` 计时、且不豁免串行兄弟而制造两套真源：

    * 计时基线 = ``queue_baseline_epoch(created_at, serial_wait_since)``——
      回炉/重派/兄弟终态刷新后重新计时，而不是任务最初创建时刻；
    * 同 ``issue_session_id`` 有 dispatched/running 兄弟占槽 → ``serial_session``
      （#3635 合法串行等待），sweeper 永不告警，此处同样不计入；
    * 阶段阈值由调用方按 sweeper 同源 env（``waiting_claim_thresholds``）换算成
      ISO 截止点传入：``dispatched`` 且无 ``runtime_session_id`` 走
      ``no_session_cutoff``（默认等于 ``wait_cutoff``），其余走 ``wait_cutoff``。
    """
    from src.domains.runtime.engine.queue_timeline import (
        PHASE_CLAIMED_NO_SESSION,
        PHASE_WAITING_CLAIM,
        classify_waiting_phase,
        parse_epoch,
        queue_baseline_epoch,
    )
    from src.domains.runtime.engine.waiting_claim import serial_holder

    _wait_cut = parse_epoch(wait_cutoff)
    _ns_cut = (parse_epoch(no_session_cutoff)
               if str(no_session_cutoff or "").strip() else _wait_cut)
    if _wait_cut is None:
        return []
    if _ns_cut is None:
        _ns_cut = _wait_cut
    counts: dict[str, int] = {}
    with _any_cursor() as c:
        def _has_col(col: str) -> bool:
            try:
                c.execute(f"SELECT {col} FROM agent_tasks WHERE 1=0")
                return True
            except Exception:  # noqa: BLE001 - 旧库缺列按缺失处理（基线回落 created_at）
                return False

        serial_sel = "serial_wait_since" if _has_col("serial_wait_since") else "''"
        try:
            rows = c.execute(
                "SELECT id, status, repo_key, created_at, " + serial_sel + ", "
                + "runtime_session_id FROM agent_tasks"
                " WHERE repo_key IS NOT NULL AND repo_key != ''"
                "   AND status IN ('queued','dispatched')"
                "   AND (started_at IS NULL OR started_at='')").fetchall()
        except Exception as e:  # noqa: BLE001 - 查询失败只丢这一项指标
            log.warning(f"alerts_task_waiting_claim: scan failed: {e}")
            return []
        for (tid, status, repo_key, created_at, serial_wait_since,
             runtime_session_id) in (rows or []):
            phase, _ = classify_waiting_phase(
                status=status, runtime_session_id=runtime_session_id, waited_seconds=None)
            if phase == PHASE_CLAIMED_NO_SESSION:
                cutoff = _ns_cut
            elif phase == PHASE_WAITING_CLAIM:
                cutoff = _wait_cut
            else:
                continue
            baseline = queue_baseline_epoch(created_at, serial_wait_since)
            if baseline is None or baseline > cutoff:
                continue
            _holder = serial_holder(c, tid)
            if _holder is None or _holder:
                continue  # 占槽判定不可得同跳过； 合法串行占槽 sweeper 不告警，此处不计
            counts[repo_key] = counts.get(repo_key, 0) + 1
    return list(counts.items())


def waiting_claim_thresholds() -> tuple[int, int]:
    """Issue #4471：等待段扫描阈值（waiting_claim, claimed_no_session）。

    与 sweeper 同一真源（``waiting_claim.thresholds`` 读 env），告警求值不再写死
    900/600——env 调低后 sweeper 已发信号，告警必须同口径响，不得口径分叉。
    """
    from src.domains.runtime.engine.waiting_claim import thresholds
    _wait, _no_session, _ = thresholds()
    return int(_wait), int(_no_session)


def idle_engine_threshold() -> int:
    """Issue #4471：空闲引擎判定阈值（queue_triage 的 idle_runtimes 等）。

    与扫描阈值同一真源（``waiting_claim.idle_threshold_seconds`` 读 env），
    面板/端点不写死 900。
    """
    from src.domains.runtime.engine.waiting_claim import idle_threshold_seconds
    return int(idle_threshold_seconds())


def queue_triage(*, repo_keys: list[str], wait_threshold_seconds: int | None = None,
                 no_session_timeout_seconds: int | None = None,
                 idle_threshold_seconds: int | None = None, limit: int = 100,
                 now: float | None = None, org_id: str = "", personal_org: bool = True,
                 uname: str = "") -> dict:
    """Issue #4471：排队体检原语——「等待中任务时间线」+「空闲引擎」组合信号。

    只读、无副作用；返回 JSON 友好 dict（见 public 约定）。判定口径全部收敛到
    ``runtime.engine.queue_timeline``（与 sweeper / 事件详情同一把尺子）：

    * waiting：``status IN ('queued','dispatched')`` 且尚未启动，逐条给出
      enqueued/queue_baseline/session_created/task_started/queue_wait_seconds，
      以及 phase（waiting_claim / claimed_no_session / serial_session）与是否越阈值；
    * idle_runtimes：在线健康、**无在飞任务**且距最近一次终态任务完成 ≥ 阈值的引擎
      （idle 口径基于任务活动而非心跳，心跳秒级刷新不能说明引擎空闲）；
    * waiting_while_idle：上述两类同时命中（绑定该引擎的等待任务 + 引擎空闲），
      即「runtime 空闲但任务不被认领」的观测信号。

    ``repo_keys`` 为空 → 直接返回空结果（调用方必须先做可见性收窄）。

    ``idle_runtimes`` 的引擎可见性与 ``/api/obs/overview`` 同源（``_cred_visibility_where``
    三口径）：凭据绑定的引擎只在 ``credential_id`` 属于可见凭据时出现，``repo_key`` 为空
    的引擎不再对所有调用者可见；``credential_id=0`` 的本机直连引擎按 ``agent_runtimes.org_id``
    归属过滤（个人口径只见平台共享的未归属行）。``org_id``/``personal_org``/``uname``
    由调用方从会话解析后传入，未传时按个人口径收紧。
    """
    import time as _time
    from src.domains.runtime.engine.health import derive_runtime_health as _derive_health
    from src.domains.runtime.engine.queue_timeline import (
        PHASE_CLAIMED_NO_SESSION,
        build_timeline, classify_waiting_phase, parse_epoch, queue_baseline_epoch,
    )
    from src.domains.runtime.engine.waiting_claim import serial_holder
    from src.kernel.org_scope import normalize_org_id as _norm_org
    from src.kernel.task_states import (
        SLOT_OCCUPYING_TASK_STATUSES, TERMINAL_TASK_STATUSES,
    )

    _now = _time.time() if now is None else float(now)
    _keys = [str(k) for k in (repo_keys or []) if str(k or "").strip()]
    # 复审 F5：未显式传阈值时取 sweeper 同源 env，避免面板默认 breached
    # 仍按写死 900/600 判定、与已调低的 sweeper/告警口径分叉（显式参数仍可覆盖）。
    if wait_threshold_seconds is None or no_session_timeout_seconds is None:
        _tw, _tn = waiting_claim_thresholds()
        if wait_threshold_seconds is None:
            wait_threshold_seconds = _tw
        if no_session_timeout_seconds is None:
            no_session_timeout_seconds = _tn
    # 复审 F1：idle 阈值同样取同源 env（显式参数仍可覆盖）。
    if idle_threshold_seconds is None:
        idle_threshold_seconds = idle_engine_threshold()
    out = {
        "generated_at": "",
        "wait_threshold_seconds": int(wait_threshold_seconds),
        "no_session_timeout_seconds": int(no_session_timeout_seconds),
        "idle_threshold_seconds": int(idle_threshold_seconds),
        "summary": {"waiting_total": 0, "breached_total": 0, "idle_runtimes": 0,
                    "waiting_while_idle": 0},
        "waiting": [],
        "idle_runtimes": [],
        "waiting_while_idle": [],
    }
    if not _keys:
        return out

    _ph = ",".join("?" * len(_keys))
    from src.domains.runtime.engine.waiting_claim import (
        TRIAGE_LIMIT_DEFAULT, TRIAGE_LIMIT_MAX)
    # 复审 F1/B2: 分页初值集中在 waiting_claim.TRIAGE_LIMIT_{DEFAULT,MAX}
    # <undecided: 实测定值>——过小丢等待任务、过大放大逐行 serial_holder 查询延迟。
    # 显式参数可覆盖; 路由层消费同一常量, 两层不再各自写死。
    _limit = max(1, min(int(limit or TRIAGE_LIMIT_DEFAULT), TRIAGE_LIMIT_MAX))

    def _has_col(c, col: str) -> bool:
        try:
            c.execute(f"SELECT {col} FROM agent_tasks WHERE 1=0")
            return True
        except Exception:  # noqa: BLE001 - 旧库缺列按缺失处理
            return False

    def _first_message_at(c, task_id: str) -> str:
        try:
            row = c.execute("SELECT MIN(created_at) FROM task_messages WHERE task_id=?",
                            (task_id,)).fetchone()
            return str((row[0] if row else "") or "")
        except Exception:  # noqa: BLE001
            return ""

    from datetime import datetime as _dt, timezone as _tz  # noqa: F401 - 局部保持零顶层依赖
    out["generated_at"] = _dt.fromtimestamp(_now, _tz.utc).isoformat()

    # 可见凭据 → 可见引擎：与 overview 同一 `_cred_visibility_where` 三口径。读失败按空集
    # 收紧（宁缺不漏），本机直连引擎另按 org 归属判定。
    try:
        _visible_creds = credential_ids_visible(
            org_id=org_id, personal_org=bool(personal_org), uname=uname, repo_keys=_keys)
    except Exception as e:  # noqa: BLE001 - 可见性解析失败不开全量
        log.warning(f"queue_triage: credential visibility failed: {e}")
        _visible_creds = []
    _org_filter = "" if personal_org else _norm_org(org_id)

    with _any_cursor() as c:
        serial_sel = "serial_wait_since" if _has_col(c, "serial_wait_since") else "''"
        try:
            rows = c.execute(
                "SELECT id, status, agent_type, repo_key, runtime_id, created_at, "
                + serial_sel + ", started_at, runtime_session_id, event_seq "
                "FROM agent_tasks WHERE repo_key IN (" + _ph + ") "
                "AND status IN ('queued','dispatched') "
                "AND (started_at IS NULL OR started_at='') "
                "ORDER BY created_at ASC LIMIT " + str(_limit),
                tuple(_keys)).fetchall()
        except Exception as e:  # noqa: BLE001 - 面板读失败降级为空
            log.warning(f"queue_triage: waiting task scan failed: {e}")
            rows = []

        for (tid, status, agent_type, repo_key, runtime_id, created_at,
             serial_wait_since, started_at, runtime_session_id,
             event_seq) in (rows or []):
            baseline = queue_baseline_epoch(created_at, serial_wait_since)
            waited = (None if baseline is None
                      else int(round(max(0.0, _now - baseline))))
            holder = serial_holder(c, tid)
            phase, breached = classify_waiting_phase(
                status=status, task_started_at=started_at,
                runtime_session_id=runtime_session_id, waited_seconds=waited,
                wait_timeout_seconds=int(wait_threshold_seconds),
                no_session_timeout_seconds=int(no_session_timeout_seconds),
                serialized=bool(holder))
            if holder is None:
                # 占槽判定不可得（瞬时 DB 错误）：面板不把它画成越界，与 sweeper/告警同口径；
                # 同一「不可判」事实只留一种表达（与 probe_waiting_claim 一致，phase 置空）。
                breached = False
                phase = None
            timeline = build_timeline(
                created_at=created_at, serial_wait_since=serial_wait_since,
                task_started_at=started_at,
                first_message_at=_first_message_at(c, tid),
                now=_now)
            out["waiting"].append({
                "task_id": str(tid),
                "status": status,
                "agent_type": agent_type or "",
                "repo_key": repo_key or "",
                "runtime_id": int(runtime_id or 0),
                "event_seq": int(event_seq or 0),
                "phase": phase,
                "breached": bool(breached),
                "waited_seconds": waited,
                "threshold_seconds": (int(no_session_timeout_seconds)
                                      if phase == PHASE_CLAIMED_NO_SESSION
                                      else int(wait_threshold_seconds)),
                "serial_holder": holder,
                **timeline,
            })

        # —— 空闲引擎：在线健康 + 无在飞任务 + 距最近终态任务完成 ≥ 阈值 ——
        # 可见性：凭据绑定的引擎限定在可见凭据内（`credential_id IN`），本机直连引擎
        # （`credential_id=0`）按 `agent_runtimes.org_id` 归属过滤；不再让空 repo_key 引擎
        # 跨用户/组织出现。org_id 列缺失（老库迁移未跑）时退化为仅凭据可见性约束。
        try:
            _has_runtime_org = _table_has_column(c, "agent_runtimes", "org_id")
        except Exception:  # noqa: BLE001 - 探测失败按缺列处理
            _has_runtime_org = False
        _runtime_cols = ("id, name, display_name, repo_key, credential_id, status, "
                         "healthy, last_seen_at" + (", org_id" if _has_runtime_org else ""))
        _cred_ids = sorted({int(x) for x in (_visible_creds or [])})
        _rt_params: list = list(_keys)
        if _cred_ids:
            _cph = ",".join("?" * len(_cred_ids))
            _vis_clause = f" AND (credential_id IN ({_cph}) OR COALESCE(credential_id,0)=0)"
            _rt_params.extend(_cred_ids)
        else:
            _vis_clause = " AND COALESCE(credential_id,0)=0"
        try:
            _runtimes = c.execute(
                "SELECT " + _runtime_cols + " FROM agent_runtimes "
                "WHERE status='online' AND healthy=1 "
                "AND (repo_key IS NULL OR repo_key='' OR repo_key IN (" + _ph + "))"
                + _vis_clause,
                tuple(_rt_params)).fetchall()
        except Exception as e:  # noqa: BLE001
            log.warning(f"queue_triage: runtime scan failed: {e}")
            _runtimes = []
        _rids = [int(r[0]) for r in (_runtimes or []) if r and r[0] is not None]
        _inflight: dict[int, int] = {}
        _last_done: dict[int, str] = {}
        # 在飞 = 已占用并发槽的活动态；queued 尚未占槽。与认领侧空槽判定同源
        # （kernel.task_states.SLOT_OCCUPYING_TASK_STATUSES）。
        _inflight_statuses = SLOT_OCCUPYING_TASK_STATUSES
        _terminal_statuses = TERMINAL_TASK_STATUSES
        if _rids:
            _rph = ",".join("?" * len(_rids))
            _iph = ",".join("?" * len(_inflight_statuses))
            _tph = ",".join("?" * len(_terminal_statuses))
            try:
                for rid, n in c.execute(
                        "SELECT runtime_id, COUNT(*) FROM agent_tasks "
                        "WHERE runtime_id IN (" + _rph + ") "
                        "AND status IN (" + _iph + ") "
                        "GROUP BY runtime_id",
                        (*_rids, *_inflight_statuses)).fetchall():
                    _inflight[int(rid)] = int(n or 0)
            except Exception as e:  # noqa: BLE001
                log.debug(f"queue_triage: inflight scan failed: {e}")
            try:
                for rid, last_at in c.execute(
                        "SELECT runtime_id, MAX(completed_at) FROM agent_tasks "
                        "WHERE runtime_id IN (" + _rph + ") "
                        "AND status IN (" + _tph + ") "
                        "GROUP BY runtime_id",
                        (*_rids, *_terminal_statuses)).fetchall():
                    if last_at:
                        _last_done[int(rid)] = str(last_at)
            except Exception as e:  # noqa: BLE001
                log.debug(f"queue_triage: last-done scan failed: {e}")
        for _row in (_runtimes or []):
            rid, name, display_name, r_repo, _cid = (
                _row[0], _row[1], _row[2], _row[3], _row[4])
            _rstatus, _rlast = _row[5], _row[7]
            _rorg = _row[8] if _has_runtime_org else ""
            rid = int(rid)
            _cid = int(_cid or 0)
            if _cid:
                # 远端引擎：在线新鲜度与 overview 同源，reaper 翻 offline 前的窗口内
                # 不再把 stale 心跳画成 idle（F1）。
                if _derive_health(str(_rstatus or ""), _rlast, _now) != "online":
                    continue
            elif _has_runtime_org:
                # 本机直连引擎无凭据可判：按 org 归属。个人口径只见未归属（平台共享）行，
                # 团队口径可见未归属行与本组织行。
                _row_org = _norm_org(_rorg)
                _allowed = (("", _org_filter) if _org_filter else ("",))
                if _row_org not in _allowed:
                    continue
            if _inflight.get(rid, 0) > 0:
                continue
            last_at = _last_done.get(rid, "")
            last_epoch = parse_epoch(last_at)
            if last_epoch is None:
                continue  # 无历史终态 → 空闲时长不可判定，不伪造
            idle_seconds = int(round(max(0.0, _now - last_epoch)))
            if idle_seconds < int(idle_threshold_seconds):
                continue
            out["idle_runtimes"].append({
                "runtime_id": rid,
                "name": name or "",
                "display_name": display_name or "",
                "repo_key": r_repo or "",
                "idle_seconds": idle_seconds,
                "last_task_at": last_at,
            })

    _idle_ids = {r["runtime_id"] for r in out["idle_runtimes"]}
    out["waiting_while_idle"] = [
        w["task_id"] for w in out["waiting"]
        if int(w.get("runtime_id") or 0) in _idle_ids
    ]
    out["summary"] = {
        "waiting_total": len(out["waiting"]),
        "breached_total": sum(1 for w in out["waiting"] if w.get("breached")),
        "idle_runtimes": len(out["idle_runtimes"]),
        "waiting_while_idle": len(out["waiting_while_idle"]),
    }
    return out


def alerts_task_terminal(fail_cutoff: str) -> list[tuple]:
    """按仓库×状态统计窗口内终态任务 [(repo_key, status, count)]。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, status, COUNT(*) FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status IN ('completed','failed','cancelled')"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            " GROUP BY repo_key, status", (fail_cutoff,))
        return [tuple(r) for r in (c.fetchall() or [])]


def alerts_task_timeout(fail_cutoff: str, signature: str) -> list[tuple]:
    """窗口内「超时失败」按仓库计数 [(repo_key, count)]（按 result_text/errors 签名匹配）。"""
    like = f"%{signature}%"
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, COUNT(*) FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status='failed'"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            "   AND (result_text LIKE ? OR errors LIKE ?)"
            " GROUP BY repo_key", (fail_cutoff, like, like))
        return [tuple(r) for r in (c.fetchall() or [])]


#任务 errors 里的缺交接判定条目（`HANDOFF_MISSING`，handoff_guard 判定缺交接时写入）。
HANDOFF_MISSING_SIGNATURE = "HANDOFF_MISSING"


def alerts_completed_no_handoff_split(
        window_cutoff: str, presence_cutoff: str,
        signature: str = HANDOFF_MISSING_SIGNATURE) -> list[tuple]:
    """按「存在期」保留维度、按「统计窗口」计数：[(repo_key, window_count)]。

    口径：`status='completed'` + `completed_at` 时间下界 + errors 里出现
    `HANDOFF_MISSING` 结构化条目（交接闸门判定缺交接时由 guard 写入，
    之后告警是否发出不影响计入）。
    失败任务的缺交接不计入本规则（失败率另有 task_failure_rate）。

    Issue #5484 P1：告警求值器只遍历本轮有指标的仓库；若某仓库的缺交接完成后
    滑出 1h 统计窗口就从维度集合里消失，已 firing 的事件永远等不到 resolved。
    这里用更长的存在期（必须 > 统计窗口）保留仓库维度，窗口计数可为 0——求值器
    据此走 0 值 → resolved 分支，与 #3750 webhook 拒绝的 PRESENCE 同型。
    **本函数是唯一生产口径**：早先只看统计窗口的同名计数版已删除（它返回的维度
    会随窗口漂移，告警事件收不了口），新增调用方一律走这里。
    """
    like = f"%{signature}%"
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, SUM(CASE WHEN completed_at >= ? THEN 1 ELSE 0 END)"
            " FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status='completed'"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            "   AND errors LIKE ?"
            " GROUP BY repo_key", (window_cutoff, presence_cutoff, like))
        return [(r[0], int(r[1] or 0)) for r in (c.fetchall() or [])]


#配置故障升级标记（）：与 `runtime.engine.transient_retry.MODEL_CONFIG_ALERT`
#同一字面量；跨域不 import 对方内部模块，常量在本域单独声明，改动需两侧同步。
MODEL_CONFIG_ALERT_SIGNATURE = "MODEL_CONFIG_ALERT"


def alerts_task_model_config_alert(
        cutoff: str,
        signature: str = MODEL_CONFIG_ALERT_SIGNATURE) -> list[tuple]:
    """窗口内「模型配置故障」失败任务按仓库计数 [(repo_key, count)]。

    口径与 `alerts_task_timeout` 一致（`status='failed'` + `completed_at` 时间下界 + 签名 LIKE），
    **不新增扫描形态**。签名由 `transient_retry.record_model_config_error` 写入：同一 task 在
    24h 内 `Model not found` ≥2 次时，errors 里留下 escalated 的 `MODEL_CONFIG_ALERT` 条目，
    与 #1985 引擎永久离线熔断（runtime 在线数）区分——本条是配置错位反复命中。

    **必须同时命中 escalated 标记**（Issue #3822 审查 Required）：`record_model_config_error`
    首次命中（count=1）就已写入 `MODEL_CONFIG_ALERT` 条目，仅凭签名会把单次 `Model not found`
    也算成配置故障（severity=critical）。只有 `escalated: true`（24h 内 ≥2 次）才计入。
    """
    like = f"%{signature}%"
    escalated = ('%"escalated": true%', "%'escalated': True%")
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, COUNT(*) FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status='failed'"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            "   AND ((errors LIKE ? AND (errors LIKE ? OR errors LIKE ?))"
            "        OR (result_text LIKE ? AND (result_text LIKE ? OR result_text LIKE ?)))"
            " GROUP BY repo_key",
            (cutoff, like, escalated[0], escalated[1],
             like, escalated[0], escalated[1]))
        return [tuple(r) for r in (c.fetchall() or [])]


SANDBOX_SETUP_STATS_CODE = "SANDBOX_SETUP_STATS"


def alerts_sandbox_setup_metrics(cutoff: str,
                                 signature: str = SANDBOX_SETUP_STATS_CODE) -> list[tuple]:
    """窗口内云沙箱建箱失败/重试指标，按 (仓库, reason, provider) 聚合。

    返回 `[(repo_key, reason, provider, failed_count, retry_count, exhausted_count)]`。

    口径：`agent_tasks.errors` 里由 `sandbox_setup_retry.record_setup_failure()` 维护的
    单条累计条目 `SANDBOX_SETUP_STATS`（failed_count/retry_count/exhausted_count 三个
    计数器）——每次建箱尝试（含被退避吸收的抖动）都进同一条，不会被 errors 5 槽截断。
    时间窗按 `COALESCE(completed_at, created_at)`（重试回队会刷新 created_at），
    与 `alerts_task_timeout` 同口径的「窗口下界」筛选，不新增扫描形态。

    Issue #4449：单条 `errors LIKE` 前缀在窗口下界之外的行不参与（SQL 下界先裁）。
    """
    like = f"%{signature}%"
    rows: list[tuple] = []
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, errors FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND errors IS NOT NULL AND errors != '' AND errors LIKE ?"
            "   AND ((completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?)"
            "        OR (created_at IS NOT NULL AND created_at != '' AND created_at >= ?))",
            (like, cutoff, cutoff))
        rows = [tuple(r) for r in (c.fetchall() or [])]
    out: dict[tuple, list[int]] = {}
    for repo_key, raw in rows:
        try:
            entries = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("error_code") != signature:
                continue
            if str(entry.get("last_seen_at") or "") < cutoff:
                continue
            key = (str(repo_key), str(entry.get("reason") or "other"),
                   str(entry.get("provider") or ""))
            acc = out.setdefault(key, [0, 0, 0])
            acc[0] += int(entry.get("failed_count") or 0)
            acc[1] += int(entry.get("retry_count") or 0)
            acc[2] += int(entry.get("exhausted_count") or 0)
    return [(k[0], k[1], k[2], v[0], v[1], v[2]) for k, v in out.items()]


#沙箱资源/限流指标载体（）：与 engine.sandbox_resource.STATS_CODE 同字面量。
SANDBOX_RESOURCE_STATS_CODE = "SANDBOX_RESOURCE_STATS"


def alerts_sandbox_resource_metrics(cutoff: str,
                                    signature: str = SANDBOX_RESOURCE_STATS_CODE) -> list[tuple]:
    """窗口内沙箱限流/资源不足回队指标，按 (仓库, reason, provider) 聚合。

    返回 `[(repo_key, reason, provider, requeue_count, throttled_count, resource_count)]`。
    数据源：`agent_tasks.errors` 的累计条目 `SANDBOX_RESOURCE_STATS`（每次命中回队或
    收到迟到上报都计数，单条不增槽位）。
    """
    like = f"%{signature}%"
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, errors FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND errors IS NOT NULL AND errors != '' AND errors LIKE ?"
            "   AND ((completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?)"
            "        OR (created_at IS NOT NULL AND created_at != '' AND created_at >= ?))",
            (like, cutoff, cutoff))
        rows = [tuple(r) for r in (c.fetchall() or [])]
    out: dict[tuple, list[int]] = {}
    for repo_key, raw in rows:
        try:
            entries = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("error_code") != signature:
                continue
            if str(entry.get("last_seen_at") or "") < cutoff:
                continue
            key = (str(repo_key), str(entry.get("reason") or "other"),
                   str(entry.get("provider") or ""))
            acc = out.setdefault(key, [0, 0, 0])
            acc[0] += int(entry.get("requeue_count") or 0)
            acc[1] += int(entry.get("throttled_count") or 0)
            acc[2] += int(entry.get("resource_count") or 0)
    return [(k[0], k[1], k[2], v[0], v[1], v[2]) for k, v in out.items()]


#: 声明容量 > 真实池容量审计条目（Issue #6924）：与 engine.sandbox_setup_retry 同字面量。
SANDBOX_CAPACITY_INCONSISTENT_CODE = "SANDBOX_CAPACITY_INCONSISTENT"


def alerts_sandbox_capacity_inconsistent(cutoff: str,
                                         signature: str = SANDBOX_CAPACITY_INCONSISTENT_CODE
                                         ) -> list[tuple]:
    """窗口内「声明 max_sandboxes > 真实池容量」不一致指标，按 (仓库, provider) 聚合。

    返回 `[(repo_key, provider, inconsistent_count)]`。数据源：`agent_tasks.errors`
    的审计条目 `SANDBOX_CAPACITY_INCONSISTENT`（由
    `sandbox_setup_retry.note_capacity_inconsistency` 写入）。
    """
    like = f"%{signature}%"
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, errors FROM agent_tasks"
            " WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND errors IS NOT NULL AND errors != '' AND errors LIKE ?"
            "   AND ((completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?)"
            "        OR (created_at IS NOT NULL AND created_at != '' AND created_at >= ?))",
            (like, cutoff, cutoff))
        rows = [tuple(r) for r in (c.fetchall() or [])]
    out: dict[tuple, int] = {}
    for repo_key, raw in rows:
        try:
            entries = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except Exception:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("error_code") != signature:
                continue
            if str(entry.get("last_seen_at") or "") < cutoff:
                continue
            key = (str(repo_key), str(entry.get("provider") or ""))
            out[key] = out.get(key, 0) + int(entry.get("inconsistent_count") or 0)
    return [(k[0], k[1], v) for k, v in out.items()]


def sandbox_provider_ids_visible_to_org(org_id) -> list:
    """org 圈定的启用 provider id 列表（Issue #4888 obs 看板越权修复 F1）。

    圈定链：provider 行带 ``runtime_credential_id`` → 凭据行带 ``org_id``。
    真实团队组织 → 只返回绑定到**本组织凭据**的启用 provider（跨组织不可枚举）；
    个人空间口径（org_id 空/'0'）返回 **None 哨兵**而非空列表——个人空间是运营
    视角，与 ops 看板引擎口径（``_filter_org_id=0`` 不加 WHERE）同约定走全量，
    由调用方把 None 原样传给 snapshot/active_max 的「全量」分支。

    空列表 = 「真实组织但零 provider」，与 None = 「个人空间全量」语义严格分开，
    防止空列表被下游当全量吞掉（``sandbox_provider_capacity_rows([])`` 即全量）。

    .. deprecated:: 2026-12-02（QA 第 3 轮 F1 终裁）
        消费方（obs sandbox-resource ``providers`` 段 / ops 看板
        ``sandbox_providers`` 段）已按"运维视角收窄"整体移除（前端零消费者，
        属越权暴露面）。保留本函数仅供 admin 管理界面后续接入圈定需求；
        ``providers`` 容量水位请走 admin provider-configs 接口。
    """
    _org = str(org_id or "").strip()
    if not _org or _org == "0":
        return None  # noqa: RET501 - None 哨兵（见 docstring），非「无 provider」
    with _any_cursor() as c:
        c.execute("SELECT id FROM runtime_credentials WHERE org_id=?", (_org,))
        cred_ids = {str(r[0]) for r in (c.fetchall() or [])}
    if not cred_ids:
        return []
    from src.domains.mgmt.public import (sandbox_provider_credential_ids,
                                          sandbox_providers_all)
    all_rows = sandbox_providers_all() or []
    all_ids = [str(p[0]) for p in all_rows]
    if not all_ids:
        return []
    prov_cred = sandbox_provider_credential_ids(all_ids) or {}
    return [pid for pid in all_ids
            if str(prov_cred.get(pid) or 0) in cred_ids]


def sandbox_provider_active_max(provider_ids=None) -> list[tuple]:
    """启用 Provider 的 (provider_id, platform, active_count, max_sandboxes)。

    .. note:: 消费状态（QA 第 6 轮 I2，2026-12-02）：原用户侧消费方（obs
        ``providers`` 段）已移除（F1 终裁），**当前无生产消费点**——保留供
        admin 管理界面后续接入（登记于 PUBLIC_PRIMITIVES）。

    ``provider_ids=None`` → 全量（个人空间/运营口径，原行为）；
    给定列表 → 只取这些（Issue #4888 obs 越权修复：org member 只看本组织凭据
    绑定的 provider）。**空列表按空处理**（真实组织零 provider），与
    ``sandbox_provider_capacity_rows`` 的「空=全量」约定相反——本函数面向
    已圈定的调用方，绝不把空圈当全量。
    """
    from src.domains.mgmt.public import sandbox_provider_capacity_rows
    keys = None if provider_ids is None else \
        [str(x) for x in (provider_ids or []) if str(x or "").strip()]
    if keys is not None and not keys:
        return []
    rows = sandbox_provider_capacity_rows(keys) or []
    out = []
    for pid, platform, mx in rows:
        try:
            active = cloud_sandboxes_active_count([pid])
        except Exception:
            active = 0
        out.append((str(pid), str(platform or ""), int(active or 0), int(mx or 0)))
    return out


def alerts_task_mutation(mut0_cutoff: str, mut1_cutoff: str) -> list[tuple]:
    """突变检测两窗口 [(repo_key, status, 本窗口数, 上一窗口数)]。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT repo_key, status,"
            " SUM(CASE WHEN completed_at > ? THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN completed_at > ? AND completed_at < ? THEN 1 ELSE 0 END)"
            " FROM agent_tasks WHERE repo_key IS NOT NULL AND repo_key != ''"
            "   AND status IN ('completed','failed','cancelled')"
            "   AND completed_at IS NOT NULL AND completed_at != '' AND completed_at >= ?"
            " GROUP BY repo_key, status",
            (mut0_cutoff, mut1_cutoff, mut0_cutoff, mut1_cutoff))
        return [tuple(r) for r in (c.fetchall() or [])]


def alerts_task_rows_total() -> int:
    """agent_tasks 总行数（体量类告警的求值输入）。"""
    with _any_cursor() as c:
        c.execute("SELECT COUNT(*) FROM agent_tasks")
        return int((c.fetchone() or [0])[0] or 0)


def alerts_credential_heartbeats() -> list[tuple]:
    """未吊销凭据的 (status, last_seen_at) 清单（在线率求值用）。"""
    with _any_cursor() as c:
        c.execute("SELECT status, last_seen_at FROM runtime_credentials "
                  "WHERE status != 'revoked'")
        return [tuple(r) for r in (c.fetchall() or [])]


def disk_sampler_snapshot_any() -> list[tuple]:
    """节点磁盘容量快照（Issue #4374）：一条查询取全部未吊销凭据的容量列。

    返回列序：
    ``(credential_id, runtime_id, host, disk_avail_bytes, disk_total_bytes,
       disk_inode_avail, disk_inode_total, disk_reported_at, disk_pressure_state)``

    - 一个凭据 = 一台 worker 节点；``runtime_id`` 取其名下最小引擎 id（无引擎则 0），
      供 /metrics 的 ``{host,runtime_id}`` 标签；不按引擎展开（避免同节点多序列）；
    - 旧 worker 未上报 → 容量列为 NULL，由调用方判「无数据」而不是当作 0 字节；
    - 列不存在（迁移未跑）→ 返回空列表并 debug 日志，调用方降级不告警。
    """
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT rc.id, "
                " COALESCE((SELECT MIN(ar.id) FROM agent_runtimes ar "
                "           WHERE ar.credential_id=rc.id), 0) AS runtime_id,"
                " COALESCE(NULLIF(rc.name,''), NULLIF(rc.device_name,''), 'unknown') AS host,"
                " rc.disk_avail_bytes, rc.disk_total_bytes, rc.disk_inode_avail,"
                " rc.disk_inode_total, rc.disk_reported_at, rc.disk_pressure_state"
                " FROM runtime_credentials rc WHERE rc.status != 'revoked'")
            return [tuple(r) for r in (c.fetchall() or [])]
    except Exception as e:  # noqa: BLE001 - 迁移未跑/列缺失时调用方 fail-open
        log.debug(f"disk sampler snapshot skipped: {e}")
        return []


# 可见性查询的仓库 IN 分块上限：guest 组织可能命中上千个 repo_key，
# 单条 IN 会在 MySQL 上撑大解析与包体；分块后按 id 去重，结果集不变。
_CRED_VIS_CHUNK = 200


def _cred_visibility_where(org_id: str = "", personal_org: bool = True,
                           uname: str = "", repo_keys=None) -> tuple[str, list]:
    """凭据可见性 WHERE 片段（三口径，`?` 占位符）。

    - 非个人组织：只按 org_id 隔离；
    - 指定仓库：global + 本人 user + 该仓 worker；
    - 其余：global + 本人 user。

    标识符（列名/表名）全部是本函数内的字面量，调用方只能传口径参数，
    不能传 SQL 片段。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    if org_id and not personal_org:
        return " AND org_id=?", [org_id]
    if keys:
        # 调用方可能传裸名（owner/repo）或带平台前缀的 repo_key：逐键展开候选面
        # （repo_key_candidates），使绑定表/主仓库列两种存量写法都可比。
        from src.kernel.repo_key import repo_key_candidates as _rkc

        _expanded: list[str] = []
        for _k in keys:
            for _c in _rkc(_k) or [_k]:
                if _c and _c not in _expanded:
                    _expanded.append(_c)
        ph = ",".join(["?"] * len(_expanded))
        # repo 作用域的仓判定改为「绑定集合有交集」。命中三路——
        # repo_key（主仓库）/ owner_id（历史「仓库 scope 存 owner_id」行）/ 绑定表
        # （多仓集合）。三路并集保证回填未跑、或旧行只写 owner_id 时仍等价可见。
        return (
            " AND (scope='global' OR (scope='user' AND owner_name=?)"
            f" OR repo_key IN ({ph}) OR owner_id IN ({ph})"
            " OR id IN (SELECT credential_id FROM grape_t_runtime_credential_repos"
            f" WHERE repo_key IN ({ph}) AND runtime_credentials.scope='repo'))",
            [uname, *_expanded, *_expanded, *_expanded])
    return " AND (scope='global' OR (scope='user' AND owner_name=?))", [uname]


def credential_ids_visible(org_id: str = "", personal_org: bool = True,
                           uname: str = "", repo_keys=None) -> list[int]:
    """可见凭据 id（三口径：非个人组织按 org_id / 指定仓库 / 个人全局）。

    与 dashboard 的 worker 可见性同一套语义，条件在本域拼；调用方只传口径参数。
    """
    frag, params = _cred_visibility_where(org_id, personal_org, uname, repo_keys)
    with _any_cursor() as c:
        c.execute("SELECT id FROM runtime_credentials WHERE status != 'revoked'" + frag, params)
        return [int(r[0]) for r in (c.fetchall() or [])]


def runtime_credentials_visible_rows(org_id: str = "", personal_org: bool = True,
                                     uname: str = "", repo_keys=None) -> list[tuple]:
    """可见凭据 `(id, device_name, name)`（未注销，按 id 升序）。

    insight 的设备资源曲线原先把可见性 WHERE 片段拼进 SQL 直查本表：三库拆分后
    进程库没有 runtime_credentials（视图 0）→ 1146 被 except 吞成空列表，曲线恒空。
    谓词三口径与 `credential_ids_visible` 同源（同一 helper），本函数只多取两列。

    仓库 IN 列表按 `_CRED_VIS_CHUNK` 分块：`scope='global'` 行会命中每个分块，
    因此跨块按 id 去重后仍按 id 升序返回（结果集与顺序和原单条 SQL 一致）。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    rows: dict[int, tuple] = {}
    if org_id and not personal_org:
        chunks: list[list[str]] = [keys]
    else:
        chunks = [keys[i:i + _CRED_VIS_CHUNK] for i in range(0, len(keys), _CRED_VIS_CHUNK)]
    for chunk in chunks or [[]]:
        frag, params = _cred_visibility_where(org_id, personal_org, uname, chunk)
        with _any_cursor() as c:
            c.execute("SELECT id, device_name, name FROM runtime_credentials"
                      " WHERE status != 'revoked'" + frag, params)
            for r in (c.fetchall() or []):
                rows[int(r[0])] = tuple(r)
    return [rows[k] for k in sorted(rows)]


# ── 总览聚合基集（insight/observability/overview.py）──
# 原实现两条 SQL 用 insight 进程主库游标直查本域两张表（agent_tasks / runtime_credentials）。
# 三库独立后 insight 进程库没有这两张表（视图 0）→ 1146，被调用方同名 `except` 吞成
# 「任务图全空 / 成功率 None / 设备 0/0」，日志不带表名，页面静默降级。
# 本原语把两条语句收在本域：自有 DSN 打 runtime，单库/测试拓扑回落进程库，两条拓扑
# 同一份语句。语句文本固定在本模块（`{ph}` 只按值个数展开占位符）；调用方只能传值
# 列表与可见性口径参数，不接受拼接 SQL / 表名 / 列名。

_OBS_OVERVIEW_TASK_QUERY = (
    "SELECT id, status, repo_key, agent_type, created_at, started_at, completed_at"
    " FROM agent_tasks WHERE repo_key IN ({ph})")
# 粗筛窗口：created_at/completed_at 至少一侧落在窗口内，排队中的任务（无完成时间、
# 可能创建于窗口外）按 status 保留，与调用方原口径（queue_depth 数全部 queued/dispatched）一致。
# 精确窗口/分桶仍由调用方 Python 侧做（跨方言时间格式归一，见 overview 模块头注释 1）。
_OBS_OVERVIEW_TASK_QUERY_SINCE = _OBS_OVERVIEW_TASK_QUERY + (
    " AND (created_at >= ? OR completed_at >= ? OR status IN ('queued','dispatched'))")

# 凭据基集：`id` 仅作跨分块去重键（`scope='global'` 行会命中每个分块），
# 返回给调用方的仍是原 SQL 的两列 `(status, last_seen_at)`，列序不变。
_OBS_OVERVIEW_CREDENTIAL_STATUS_QUERY = (
    "SELECT status, last_seen_at, id FROM runtime_credentials WHERE status != 'revoked'")


def obs_overview_task_rows_any(repo_keys, since: str = "") -> list[tuple]:
    """总览任务基集（7 列，列序与 insight 原 SQL 逐字一致；无排序）。

    列为 `(id, status, repo_key, agent_type, created_at, started_at, completed_at)`。
    ``since`` 非空时在 SQL 侧做粗筛（created_at/completed_at >= since 或仍在排队），
    精确窗口与分桶仍在调用方；``since`` 为空保持原行为（拉该仓库范围全部行）。
    空/None 仓库键与重复键丢弃，空列表返回 `[]` 且零 SQL。仓库键按 `_CRED_VIS_CHUNK`
    分块：agent_tasks 每行只有一个 repo_key，分块之间不会重复，行集合与一次 `IN` 等价。
    """
    keys: list[str] = []
    seen: set[str] = set()
    for k in (repo_keys or []):
        s = str(k or "")
        if not s or s in seen:
            continue
        seen.add(s)
        keys.append(s)
    out: list[tuple] = []
    for i in range(0, len(keys), _CRED_VIS_CHUNK):
        part = keys[i:i + _CRED_VIS_CHUNK]
        ph = ", ".join(["?", ] * len(part))
        sql = _OBS_OVERVIEW_TASK_QUERY_SINCE if since else _OBS_OVERVIEW_TASK_QUERY
        args: tuple = tuple(part) + ((since, since) if since else ())
        with _any_cursor() as c:
            c.execute(sql.replace("{ph}", ph), args)
            out.extend(tuple(r) for r in (c.fetchall() or []))
    return out


def obs_overview_credential_status_rows_any(org_id: str = "", personal_org: bool = True,
                                            uname: str = "", repo_keys=None) -> list[tuple]:
    """可见凭据的 `(status, last_seen_at)`（未注销；两列列序同 insight 原 SQL）。

    三口径可见性与 `credential_ids_visible` / `runtime_credentials_visible_rows` 同源
    （同一个 `_cred_visibility_where`）：非个人组织按 `org_id` 隔离；指定仓库时
    `global + 本人 user + 该仓 worker`；否则 `global + 本人 user`。
    只回元组原值 —— 在线判定（`derive_runtime_health`）与「非 revoked 也算总数」的
    计数口径是 insight 展示语义，留调用方。跨分块按 id 去重后按 id 升序返回
    （结果集与一次 `IN` 等价；顺序确定，便于断言）。
    """
    keys = [str(k) for k in (repo_keys or []) if k]
    rows: dict[Any, tuple] = {}
    if org_id and not personal_org:
        chunks: list[list[str]] = [[]]
    else:
        chunks = [keys[i:i + _CRED_VIS_CHUNK] for i in range(0, len(keys), _CRED_VIS_CHUNK)]
    for chunk in chunks or [[]]:
        frag, params = _cred_visibility_where(org_id, personal_org, uname, chunk)
        with _any_cursor() as c:
            c.execute(_OBS_OVERVIEW_CREDENTIAL_STATUS_QUERY + frag, params)
            for r in (c.fetchall() or []):
                rows[r[2]] = (r[0], r[1])
    return [rows[k] for k in sorted(rows)]



def task_issue_repo(task_id: str):
    """任务所属 (issue_id, repo_key)；无行返回 None。"""
    with _any_cursor() as c:
        c.execute("SELECT issue_id, repo_key FROM agent_tasks WHERE id=? LIMIT 1", (task_id,))
        return c.fetchone()


def resolve_target_repo_any(repo_key: str, issue_number="", scene_id: str = "",
                            carried: dict | None = None) -> dict:
    """场景声明的目标实现仓 ``{"repo_key","branch","source"}``（Issue #6471）。

    委托 ``target_repo_dispatch.resolve_target_repo``（唯一解析实现），让跨域调用方
    （mgmt 换券、api 会话作用域）复用同一解析口径：显式 ``target_repo`` > 标注 role
    的 ``linked_repos`` > ``carried`` > Issue 正文声明 > 回退宿主仓。解析异常一律
    回退宿主仓，绝不放宽授权。
    """
    from src.domains.runtime.engine.target_repo_dispatch import resolve_target_repo
    return resolve_target_repo(repo_key, scene_id, issue_number, carried=carried)


def skills_by_ids(skill_ids) -> list[tuple]:
    """按 id 批量取技能（id, name, display, agent_type, description, scope），只取启用行。"""
    ids = [int(i) for i in (skill_ids or []) if str(i).strip()]
    if not ids:
        return []
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(f"SELECT id, skill_name, display_name, agent_type, description, scope "
                  f"FROM skill WHERE id IN ({ph}) AND is_active=1", ids)
        return [tuple(r) for r in (c.fetchall() or [])]


def skills_by_names_scoped(skill_names, scopes=("official", "repo")) -> list[tuple]:
    """按名字批量取技能，**限定作用域**并给出确定性顺序。

    `skill` 表的唯一性是 `UNIQUE (skill_name, scope, owner_id)`，同名技能可在不同 scope
    下各有一条。因此按名字解析必须限定作用域并固定顺序（scope 优先级 → id 升序），
    否则会出现「显示/绑定到了另一条同名技能」。

    返回行：(id, skill_name, display_name, agent_type, description, scope)
    """
    names = [str(n).strip() for n in (skill_names or []) if str(n).strip()]
    scopes = tuple(str(s) for s in (scopes or ()) if str(s))
    if not names or not scopes:
        return []
    ph = ",".join(["?"] * len(names))
    sph = ",".join(["?"] * len(scopes))
    # 作用域优先级用**参数化** CASE 表达，不拼字面量；非白名单作用域直接拒绝，
    # 避免调用方透传外部值时成为注入面（与 configs/table_ownership 的域边界一致）。
    _SCOPE_ALLOW = ("official", "repo")
    _bad = [s for s in scopes if s not in _SCOPE_ALLOW]
    if _bad:
        raise ValueError(f"unsupported skill scope(s): {_bad}; allowed: {_SCOPE_ALLOW}")
    order = " ".join([f"WHEN ? THEN {k}" for k in range(len(scopes))])
    with _any_cursor() as c:
        c.execute(
            f"SELECT id, skill_name, display_name, agent_type, description, scope "
            f"FROM skill WHERE skill_name IN ({ph}) AND is_active=1 AND scope IN ({sph}) "
            f"ORDER BY CASE scope {order} ELSE {len(scopes)} END, id ASC",
            list(names) + list(scopes) + list(scopes))
        return [tuple(r) for r in (c.fetchall() or [])]


def resolve_skills_by_names(skill_names, scopes=("official", "repo")) -> dict:
    """名字 → 行（确定性）。同名多命中时取作用域优先级最高、id 最小的一条。"""
    out = {}
    for row in skills_by_names_scoped(skill_names, scopes):
        out.setdefault(str(row[1]), row)
    return out


def skill_names_active_scoped(skill_names, scopes=("official", "repo")) -> set:
    """名字 → 是否仍有启用且属于给定作用域的技能（「已删除」判定的收窄口径）。

    与 scene_sync._query_active_skill_names 的 `is_active=1 AND scope IN ('official','repo')` 一致。
    """
    return set(resolve_skills_by_names(skill_names, scopes).keys())


def skill_ids_by_names(skill_names, scopes=("official", "repo")) -> dict:
    """名字 → id（确定性、限定作用域）；用于把 skill_id=0 的老绑定补齐。"""
    return {n: int(r[0]) for n, r in resolve_skills_by_names(skill_names, scopes).items()}


def skill_ids_active(skill_ids) -> list[int]:
    """批量校验技能 id 仍启用；返回命中的 id 列表。"""
    ids = [int(i) for i in (skill_ids or []) if str(i).strip()]
    if not ids:
        return []
    ph = ",".join(["?"] * len(ids))
    with _any_cursor() as c:
        c.execute(f"SELECT id FROM skill WHERE id IN ({ph}) AND is_active=1", ids)
        return [int(r[0]) for r in (c.fetchall() or [])]


def scene_skill_search(user_id: str, repo_key: str, q: str = "", scope: str = "",
                       page: int = 1, page_size: int = 50, agent_type: str = "") -> tuple:
    """场景页技能下拉：可见范围 = 官方 + 本人 + 该仓，可按关键词/范围/角色过滤，返回 (total, rows)。

    条件在本域拼（skill 归运行域），调用方只给口径参数。
    agent_type 非空时按职责过滤：只返回同角色技能与「未标注角色」的通用技能
    （存量内建包 agent_type 为空，一律视为通用，否则下拉会被清空）。
    """
    where = ["(scope='official' OR (scope='user' AND owner_id=?) OR (scope='repo' AND owner_id=?))"]
    params: list = [user_id, repo_key]
    if agent_type:
        where.append("(agent_type=? OR agent_type='' OR agent_type IS NULL)")
        params.append(agent_type)
    if q:
        where.append("(skill_name LIKE ? OR display_name LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]
    if scope:
        where.append("scope=?")
        params.append(scope)
    where_sql = " AND ".join(where)
    with _any_cursor() as c:
        c.execute(f"SELECT COUNT(*) FROM skill WHERE {where_sql}", params)
        total = int((c.fetchone() or [0])[0] or 0)
        offset = max(0, (int(page) - 1) * int(page_size))
        c.execute(
            "SELECT id, skill_name, display_name, scope, owner_id, description, agent_type "
            f"FROM skill WHERE {where_sql} ORDER BY scope, skill_name LIMIT ? OFFSET ?",
            params + [int(page_size), offset])
        return total, [tuple(r) for r in (c.fetchall() or [])]


def autopilot_skill_candidates(user_id: str, repo_key: str, q: str = "",
                               scope: str = "") -> list[dict]:
    """Autopilot 定时任务技能候选（问题 4，Issue #6274）。

    候选口径（与场景/节点下拉不同：自动化是仓库级共享配置，允许复用仓库自建技能）：
    - 当前仓库 repo 级技能：``scope='repo' AND owner_id=当前 repo_key``，**不限 agent_type**
      （原先只按 ``agent_type=auto`` 严格等值过滤 → 全平台 auto 技能为 0 → 下拉恒空）；
    - 通用技能：official 以及本人 user 档中 ``agent_type ∈ {'', 'auto'}``（历史内建包
      agent_type 为空，仍视为通用/纯指令可复用）。

    返回行字段：id / skill_name / display_name / scope / owner_id / description / agent_type。
    """
    _rk = str(repo_key or "").strip()
    _uid = str(user_id or "")
    if not _rk:
        return []
    conds = [
        "is_active=1",
        "("
        "(scope='repo' AND owner_id=?) OR "
        "(scope='official' AND (agent_type='' OR agent_type IS NULL OR agent_type='auto')) OR "
        "(scope='user' AND owner_id=? AND (agent_type='' OR agent_type IS NULL OR agent_type='auto'))"
        ")",
    ]
    params: list = [_rk, _uid]
    _q = (q or "").strip()
    if _q:
        conds.append("(skill_name LIKE ? OR display_name LIKE ? OR description LIKE ?)")
        _like = f"%{_q}%"
        params.extend([_like, _like, _like])
    _scope = (scope or "").strip()
    if _scope:
        conds.append("scope=?")
        params.append(_scope)
    order_by = ("ORDER BY CASE scope WHEN 'repo' THEN 0 WHEN 'official' THEN 1 "
                "WHEN 'user' THEN 2 ELSE 9 END, skill_name")
    with _any_cursor() as c:
        c.execute(
            "SELECT id, skill_name, display_name, scope, owner_id, description, agent_type "
            f"FROM skill WHERE {' AND '.join(conds)} {order_by}", params)
        rows = [tuple(r) for r in (c.fetchall() or [])]
    return [{"id": r[0], "skill_name": r[1], "display_name": r[2] or r[1],
             "scope": r[3] or "", "owner_id": r[4] or "",
             "description": r[5] or "", "agent_type": r[6] or ""} for r in rows]


def serial_pr_release_allowed() -> bool:
    """超时解除串行开关（Issue #6274 问题 3，默认关闭）。"""
    from src.domains.runtime.engine.serial_pr_guard import serial_pr_release_on_timeout
    return serial_pr_release_on_timeout()


def _serial_pr_waiting_coding_issues(cutoff_str: str, limit: int) -> list:
    """读取超过阈值仍未建 PR 的后序 coding issue（Issue #6274 问题 3）。

    数据源：``events`` 表 coding 派发的 ``a2a_event`` 行。仍在非终态且创建时间早于阻塞
    阈值 → 视为「后序 issue 超过阈值仍未建 PR」。有界（LIMIT）+ 独立 try/except：
    查询失败只丢这一项，不连带其它告警指标。
    """
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT repo_key, issue_id, MIN(created_at) FROM events "
                "WHERE event_type='a2a_event' AND agent_type='coding' "
                "AND issue_id LIKE '#%' AND issue_id != '#0' "
                "AND issue_id NOT LIKE '#pr_%' "
                "AND status IN ('dispatched','running','blocked','pending_self_report') "
                "AND created_at >= ? "
                "GROUP BY repo_key, issue_id ORDER BY MIN(created_at) ASC LIMIT ?",
                (cutoff_str, max(1, int(limit))))
            return [tuple(r) for r in (c.fetchall() or [])]
    except Exception as e:  # noqa: BLE001 - 单项指标失败不得连带其它指标
        try:
            from src.kernel.config import log as _log
            _log.warning(f"serial_pr_block_metrics: waiting issue scan failed: {e}")
        except Exception:
            pass
        return []


def serial_pr_block_metrics(scan_limit: int | None = None) -> dict | None:
    """按仓库统计「超过阈值的在途 PR」与「超时仍未建 PR 的后序 issue」（Issue #6274 问题 3）。

    数据源：``events`` 表 PR 生命周期事件（opened/merged/closed）与 coding 派发事件
    （``a2a_event``）。按 ``(repo_key, pr_number)`` 取最新一条 PR 事件为末态；末态为
    opened 且持续超过 ``GRAPE_SERIAL_PR_BLOCK_HOURS``（默认 4h）→ 计为一条阻塞。后序
    coding issue 派发后超过阈值仍无 PR → 也计为阻塞（原因 ``issue_no_pr``）。开启
    ``GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT`` 时超时不再计阻塞（指标归 0 → 告警 resolved）。

    返回 ``{repo_key: {serial_pr_blocked, pr_numbers, oldest_pr, max_age_hours,
    blocked_items}}``；``blocked_items`` 每条含 issue 号 / PR 号 / 阻塞原因 / 时长，
    供告警明细使用。窗口内出现过生命周期事件或等待 issue 的仓库都会出现（即使阻塞为 0），
    供告警 resolved 收口。有界扫描 + 存在期过滤，查询失败返回 None（不影响其它指标，
    也避免瞬时故障误 resolved）。
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from src.domains.runtime.engine.serial_pr_guard import (
        evaluate_serial_pr_blocks, parse_event_ts,
        serial_pr_block_threshold_seconds, serial_pr_release_on_timeout,
        serial_pr_presence_seconds, serial_pr_scan_limit,
    )
    try:
        from src.domains.runtime.event_store import _payload_pr_number
    except Exception:
        return None
    now_ts = float(time.time())
    cutoff = _dt.now(_tz.utc) - _td(seconds=serial_pr_presence_seconds())
    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    _limit = int(scan_limit) if scan_limit else serial_pr_scan_limit()
    rows = []
    try:
        with _any_cursor() as c:
            c.execute(
                "SELECT repo_key, event_type, created_at, payload, issue_id FROM events "
                "WHERE event_type IN ('pull_request_opened','pull_request_merged',"
                "'pull_request_closed') AND created_at >= ? "
                "ORDER BY seq DESC LIMIT ?",
                (cutoff_str, max(1, _limit)))
            rows = [tuple(r) for r in (c.fetchall() or [])]
    except Exception as e:  # noqa: BLE001 - 指标失败只丢本项，不连带其它告警指标
        try:
            from src.kernel.config import log as _log
            _log.warning(f"serial_pr_block_metrics: events scan failed: {e}")
        except Exception:
            pass
        return None
    latest: dict = {}
    for repo_key, event_type, created_at, payload, issue_id in rows:
        repo = str(repo_key or "").strip()
        if not repo:
            continue
        try:
            _payload = payload
            if isinstance(_payload, str):
                import json as _json
                _payload = _json.loads(_payload or "{}")
            pr_num = _payload_pr_number(_payload if isinstance(_payload, dict) else {})
        except Exception:
            pr_num = ""
        if not pr_num:
            continue
        key = (repo, pr_num)
        if key in latest:
            continue
        _ts = parse_event_ts(created_at)
        _state = str(event_type or "").rsplit("_", 1)[-1]
        latest[key] = (repo, pr_num, _state, _ts, str(issue_id or "").strip())

    # 等待 issue：先按存在期扫描，再在纯逻辑层按阻塞阈值（更短）判定。
    _wait_cutoff_ts = now_ts - serial_pr_block_threshold_seconds()
    waiting = []
    for repo_key, issue_id, first_at in _serial_pr_waiting_coding_issues(
            cutoff_str, _limit):
        _since = parse_event_ts(first_at)
        if _since is None or _since > _wait_cutoff_ts:
            continue
        waiting.append((str(repo_key or "").strip(), str(issue_id or "").strip(), _since))

    return evaluate_serial_pr_blocks(
        list(latest.values()), now_ts, serial_pr_block_threshold_seconds(),
        serial_pr_release_on_timeout(), waiting_issues=waiting)


def runtime_with_credential(runtime_id) -> tuple | None:
    """引擎行 + 其凭据的 (credential_id, credential_scope, credential_owner_id)。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT r.credential_id, rc.scope, rc.owner_id FROM agent_runtimes r "
            "LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
            (runtime_id,))
        return c.fetchone()


def runtime_org_id(runtime_id) -> str:
    """引擎所属组织（agent_runtimes.org_id）；空串 = 平台共享 global 引擎。

    Issue #5938：场景绑定写侧校验用——非个人组织场景不允许绑定其它组织的引擎，
    global（org_id 空）引擎平台共享，不限制。
    """
    with _any_cursor() as c:
        c.execute("SELECT COALESCE(org_id, 0) FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    _val = "" if not row else str(row[0] or "").strip()
    return "" if _val in ("", "0") else _val


def runtime_capability_match(runtime_id, tag: str) -> bool:
    """引擎是否具备某能力标签（tag='all' 视为通配）。"""
    with _any_cursor() as c:
        c.execute("SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                  "AND (tag=? OR tag='all') LIMIT 1", (runtime_id, tag))
        return c.fetchone() is not None


def pool_capability_snapshot(tag: str) -> tuple[int, int, bool]:
    """场景保存期池能力快照：(引擎总数, enabled 能力行数, 是否有该 tag 引擎)。

    归属 runtime 域（`agent_runtimes` / `engine_capabilities`），三库拓扑下必须走本域
    连接；mgmt 路由直查主库会拿到空表/1146，被 `except` 吞成静默跳过（QA 复审 Required 3）。

    - `tag` 精确匹配或 `all` 通配均算命中（与 `runtime_capability_match` 同口径）；
    - 返回 enabled 能力行数供调用方做「能力数据面未回填」瞬态保护（Required 4）。
    """
    _tag = str(tag or "").strip()
    with _any_cursor() as c:
        row = c.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()
        total = int((row[0] if row else 0) or 0)
        if total <= 0 or not _tag:
            return total, 0, False
        row = c.execute(
            "SELECT COUNT(*) FROM engine_capabilities WHERE enabled=1").fetchone()
        caps = int((row[0] if row else 0) or 0)
        if caps <= 0:
            return total, 0, False
        hit = c.execute(
            "SELECT 1 FROM engine_capabilities WHERE enabled=1 "
            "AND (tag=? OR tag='all') LIMIT 1", (_tag,)).fetchone()
    return total, caps, hit is not None


def runtime_status_healthy(runtime_id) -> tuple | None:
    """引擎的 (status, healthy) 位；无行返回 None。"""
    with _any_cursor() as c:
        c.execute("SELECT status, healthy FROM agent_runtimes WHERE id=?", (runtime_id,))
        return c.fetchone()


def runtime_health_row(runtime_id) -> tuple | None:
    """Issue #3508：引擎健康判定所需最小行
    (display_name, name, credential_id, status, healthy, installed, last_seen_at)；
    行不存在返回 None。口径与 engine_health_ok 入参一致（mgmt 侧
    scenes engine-status 据此派生 reachability/health_score 结构化条目）。"""
    with _any_cursor() as c:
        c.execute(
            "SELECT display_name, name, credential_id, status, healthy, installed, last_seen_at "
            "FROM agent_runtimes WHERE id=?", (runtime_id,))
        return c.fetchone()


def devops_session_runtime_id(repo_key: str, agent_type: str) -> str:
    """仓库×代理类型绑定的引擎 id（无则空串）。"""
    with _any_cursor() as c:
        c.execute("SELECT runtime_id FROM devops_agent_session "
                  "WHERE repo_key=? AND agent_type=?", (repo_key, agent_type))
        row = c.fetchone()
        return str(row[0]) if row and row[0] else ""


# ── 分布式锁协议（`distributed_locks`，本域基表）──────────────────────────────
# 归属：`configs/table_ownership.json` → grape_runtime_db.distributed_locks。
# 调用方是 `src/kernel/lock.py`（任何进程都会抢锁：mgmt/insight/runtime 各自后台线程）。
# 三库独立后 kernel 进程库里没有这张表（视图已退役 → 1146），因此协议整体上移到
# owner 域，kernel 只保留 holder 标识与时间戳计算。
#
# 语义保持（与原 kernel 实现逐条对应，不"顺手修好"）：
# - 抢锁 = INSERT 冲突 → 查过期 → `WHERE expires_at < now` 条件 UPDATE（DB 语句即原子判据）；
# - 三步在**同一事务**内（`_any_tx`），等价于原实现整段持 `db_lock` 的单进程原子性；

# 自有 DSN 下是真事务，单库/测试拓扑回落进程库 + db_lock；
# - INSERT 主键冲突被吞掉后继续（语句级回滚，SQLite/MySQL 事务均可继续），
# 与原实现的 `except: db.rollback()` 后继续查行一致；
# - 释放只删自己的 holder；续期后 SELECT 验 holder（不依赖 rowcount，pymysql 不可靠）；
# - 清理只删「过期且非本实例 holder」的行。


def _lock_store_state():
    from src.domains.runtime import lock_store
    return lock_store


def _run_with_lock_store(op):
    """锁原语执行 + 主库只读时切 worker 本地可写降级库（Issue #7422）。"""
    lock_store = _lock_store_state()
    try:
        return op(_any_tx)
    except Exception as exc:  # noqa: BLE001 - 仅只读库异常走降级，其余原样上抛
        if not lock_store.is_readonly_error(exc):
            raise
        lock_store.mark_degraded(str(exc), exc.__class__.__name__)
        return op(lock_store.fallback_tx)


def _is_lock_insert_conflict(exc: BaseException) -> bool:
    """主键冲突（锁行已存在）：SQLite UNIQUE / MySQL 1062；只读等其余异常照常上抛。"""
    import sqlite3
    if isinstance(exc, sqlite3.IntegrityError):
        return True
    if type(exc).__name__ != "IntegrityError":
        return False
    text = str(exc).lower()
    return "unique" in text or "duplicate entry" in text or "1062" in text


def _acquire_lock_via(tx_factory, lock_key: str, holder: str, ttl: int, now: int) -> bool:
    params = (lock_key, holder, now, now + ttl, now, now)
    with tx_factory() as c:
        try:
            c.execute(_any_sql("lock_insert"), params)
        except Exception as exc:  # noqa: BLE001 - 仅主键冲突=已有锁，属协议分支
            if not _is_lock_insert_conflict(exc):
                raise
            log.debug(f"distributed lock insert conflict for {lock_key}: {exc}")
        else:
            return True

        row = c.execute(_any_sql("lock_row"), (lock_key,)).fetchone()
        if not row:
            # 冲突后行不见了（被其他进程删了）→ 重试 INSERT
            try:
                c.execute(_any_sql("lock_insert"), params)
            except Exception as exc:  # noqa: BLE001 - 同上，重试仍冲突即抢锁失败
                if not _is_lock_insert_conflict(exc):
                    raise
                log.debug(f"distributed lock insert retry conflict for {lock_key}: {exc}")
                return False
            return True

        if int(row[1] or 0) < now:
            c.execute(_any_sql("lock_takeover"), (holder, now, now + ttl, now, lock_key, now))
            row2 = c.execute(_any_sql("lock_holder"), (lock_key,)).fetchone()
            return bool(row2 and row2[0] == holder)
        return False


def acquire_distributed_lock(lock_key: str, holder: str, ttl: int, now: int) -> bool:
    """抢 per-key 分布式锁（任意拓扑）。`now` 由调用方取一次（秒），保证同一次调用内时间一致。

    Issue #7422：主锁库只读时降级到 worker 本地可写库（仍走本原语、同一套 SQL 协议），
    降级事实由 ``distributed_lock_store_state()`` 暴露，调用方必须显式标记原因码。
    """
    return _run_with_lock_store(
        lambda tx: _acquire_lock_via(tx, lock_key, holder, ttl, now))


def _release_lock_via(tx_factory, lock_key: str, holder: str) -> int:
    with tx_factory() as c:
        cur = c.execute(_any_sql("lock_release"), (lock_key, holder))
        return int(getattr(cur, "rowcount", 0) or 0)


def release_distributed_lock(lock_key: str, holder: str) -> int:
    """释放锁（只删自己 holder 的行），返回删除行数。"""
    return _run_with_lock_store(lambda tx: _release_lock_via(tx, lock_key, holder))


def _renew_lock_via(tx_factory, lock_key: str, holder: str, ttl: int, now: int) -> bool:
    with tx_factory() as c:
        c.execute(_any_sql("lock_renew"), (now + ttl, now, lock_key, holder))
        row = c.execute(_any_sql("lock_holder"), (lock_key,)).fetchone()
        return bool(row and row[0] == holder)


def renew_distributed_lock(lock_key: str, holder: str, ttl: int, now: int) -> bool:
    """续期锁（只续自己的）：UPDATE 后 SELECT 验 holder，返回是否仍持有。"""
    return _run_with_lock_store(
        lambda tx: _renew_lock_via(tx, lock_key, holder, ttl, now))


def _cleanup_locks_via(tx_factory, now: int, holder: str) -> int:
    with tx_factory() as c:
        cur = c.execute(_any_sql("lock_cleanup"), (now, holder))
        return int(getattr(cur, "rowcount", 0) or 0)


def cleanup_expired_distributed_locks(now: int, holder: str) -> int:
    """清理过期且非本实例持有的锁，返回删除行数（防表膨胀兜底）。"""
    return _run_with_lock_store(
        lambda tx: _cleanup_locks_via(tx, now, holder))


def distributed_lock_store_state() -> dict:
    """分布式锁库降级状态：``{degraded, path, reason}``（Issue #7422）。"""
    return _lock_store_state().degraded_state()


def lock_lease_status_any(lock_key: str) -> tuple | None:
    """租约状态（任意拓扑）：`(holder, expires_at)`，无锁返回 None。

    列序与原直发句逐字一致（`SELECT holder, expires_at FROM distributed_locks
    WHERE lock_key=?`），**不带** expiry 过滤——调用方（insight 采样租约的排查入口）
    需要看到「已过期但尚未被清理/接管」的行，这是同一个排查语义，不改口径。
    负参（KeyError）不吞：未登记查询属于编码错误。
    """
    return read_one_any("lock_row", (lock_key,))


# ── 指标桶取数（insight/observability/metric_rollup 跨域收口）─────────────────────
# 归属：`configs/table_ownership.json` → grape_runtime_db.{agent_tasks,events,
# runtime_credentials}。原实现在 insight 侧持进程主库游标直查这三张表：单库拓扑能跑，
# 三库拓扑下 insight 进程库没有这些表（视图已退役 → 1146），被上层 `except` 吞成
# 「空桶 / 在线数恒 0」——聚合看板静默缺数据。取数上移本域后，SQL 只留这一份。
#
# 语义保持：列序、谓词、分组与原 SQL 逐字一致；参数一律由调用方传时间串/签名，
# 不接受任何 SQL 片段。时间窗半开（>= start, < end）照抄，不改口径。


def task_status_counts_by_created_any(start_iso: str, end_iso: str) -> list[tuple]:
    """桶内新建任务按 (repo_key, status) 计数：`[(repo_key, status, n), ...]`。"""
    return read_all_any("rollup_task_counts_by_created", (start_iso, end_iso))


def task_status_counts_by_completed_any(start_iso: str, end_iso: str) -> list[tuple]:
    """桶内终态任务按 (repo_key, status) 计数：`[(repo_key, status, n), ...]`。"""
    return read_all_any("rollup_task_counts_by_completed", (start_iso, end_iso))


def task_timeout_counts_by_repo_any(start_iso: str, end_iso: str, signature: str) -> list[tuple]:
    """桶内超时失败任务按仓库计数：`[(repo_key, n), ...]`。

    `signature` 是超时失败的特征串（如 `timed out after`），LIKE 通配符由本域拼装
    （`%sig%`，两侧都要求包含），调用方不构造 SQL 片段。空签名 → 空结果（`LIKE '%%'`
    会匹配全表，等于是把「超时失败」错算成「全部失败」，宁可不出数）。
    终态 `status='timeout_failed'` 本身即超时口径，不受签名文案影响；`failed` 仍按
    `signature` 匹配。
    """
    sig = (signature or "").strip()
    if not sig:
        return []
    like = f"%{sig}%"
    return read_all_any("rollup_task_timeout_counts", (start_iso, end_iso, like, like))


def task_timing_rows_any(start_iso: str, end_iso: str) -> list[tuple]:
    """桶内已启动任务的原始时间列：`[(repo_key, created_at, started_at, completed_at), ...]`。

    排队等待/耗时的差值计算与「时间戳可解析性」判定留在调用方（那是分析口径，
    不是域数据口径）；本域只负责按 started_at 半开窗口取行。
    """
    return read_all_any("rollup_task_timing_rows", (start_iso, end_iso))


def _table_has_column(c, table: str, column: str) -> bool:
    """后端无关的列存在探测：`SELECT * ... LIMIT 0` 读 description。

    不能用 PRAGMA：`db_registry` 的薄兼容游标只对进程主库翻译 PRAGMA（MySQL 上直接
    1064），三库拓扑的产物探测必须两条后端同一写法。`table` 只接受本模块常量。
    """
    cur = c.execute(f"SELECT * FROM {table} LIMIT 0")
    return column in [str(d[0]) for d in ((cur if hasattr(cur, "description") else c).description or [])]


def runtime_heartbeat_alive_any(runtime_id) -> bool:
    """引擎行是否「status=online 且心跳新鲜」——派发前校验 runtime_id 仍可定向。

    语义与改造前逐字一致：行不存在 / ``last_seen_at`` 空 / 时间戳不可解析 → False；
    ``now - last_seen_at <= RUNTIME_STALE_SECONDS`` 才算活（**恰好等于阈值仍算活**，
    未来时间戳因差值为负也判活）。**不看 credential_id**：原调用点对本机直连行同样
    要求 online+心跳，与 ``engine_health_ok`` 的分形态口径（cid=0 免心跳）不同，勿合并。

    为什么归本域：``agent_runtimes`` 是运行域表，``RUNTIME_STALE_SECONDS`` 与
    ``parse_dt`` 也都是本域口径；api 侧只该拿布尔。改造前 api 在**自己的**连接上直发
    这条 SQL，三库独立后必 1146（表不在 api 库），校验抛错把整条派发打成 error ——
    即「带 runtime_id 的节点在独立拓扑下整条派发失败」。任意拓扑：自有 DSN 走
    db_registry，单库/测试拓扑回落进程库。
    """
    rid = int(runtime_id or 0)
    if rid <= 0:
        return False
    try:
        row = read_one_any("runtime_last_seen_online", (rid,))
    except Exception as e:
        log.warning(f"runtime_heartbeat_alive_any: lookup failed id={rid}: {e}")
        return False
    if not row or not row[0]:
        return False
    from src.domains.runtime.engine.health import parse_dt
    from src.domains.runtime.engine.engine_select import _RUNTIME_STALE_SECONDS
    ts = parse_dt(row[0])
    if ts is None:
        return False
    return time.time() - ts <= _RUNTIME_STALE_SECONDS


def runtime_model_name_any(runtime_id) -> str:
    """引擎行上配置的模型名（`agent_runtimes.model_name`），取不到一律空串。

    任意拓扑：自有 DSN 走 db_registry，单库/测试拓扑回落进程库。探测与读取都在
    **本域连接**上做——原调用点（insight/observability/llm_usage）在 insight 连接上
    探测/直读运行域表，三库独立后恒 1146（被 except 吞成 warning，配置模型回落永久失效）。
    #865 老库无 `model_name` 列 → 静默跳过（与原「缺列不报错」同口径），其余错误上抛
    由调用方决定降级。
    """
    rid = int(runtime_id or 0)
    if rid <= 0:
        return ""
    with _any_cursor() as c:
        try:
            has_col = _table_has_column(c, "agent_runtimes", "model_name")
        except Exception as e:
            log.debug(f"agent_runtimes column probe skipped id={rid}: {e}")
            return ""
        if not has_col:
            log.debug(f"agent_runtimes.model_name absent; config fallback skipped id={rid}")
            return ""
        c.execute(_any_sql("agent_runtimes_model_name"), (rid,))
        row = c.fetchone()
    if not row:
        return ""
    val = row.get("model_name") if isinstance(row, dict) else row[0]
    return str(val or "").strip()


def event_cascade_counts_by_repo_any(start_iso: str, end_iso: str) -> list[tuple]:
    """桶内事件回报丢失补偿数按仓库计数：`[(repo_key, n), ...]`。

    老库可能还没迁出 `events.report_missing` 列（Issue #1938 前）：列不存在时返回空
    列表（与原实现「探测不到列就跳过」同口径），探测在**本域连接**上做，不在调用方。
    """
    with _any_cursor() as c:
        if not _table_has_column(c, "events", "report_missing"):
            log.debug("events.report_missing absent; cascade compensation metric skipped")
            return []
        c.execute(_any_sql("rollup_event_cascade_counts"), (start_iso, end_iso))
        return list(c.fetchall() or [])


def online_credential_count_any(since_iso: str) -> int:
    """在线凭据数：未吊销、有最后心跳且不早于 `since_iso` 的凭据行数。"""
    row = read_one_any("rollup_online_credentials", (since_iso,))
    return int((row or [0])[0] or 0)


# ---------- 进程运维诊断取数（api server_common 的 /healthz 与 /health/realtime）----------
#
# 四条原 SQL 都在 api 进程主库直发：`SELECT COUNT(*) FROM agent_tasks`（readiness 表探活）、
# 状态分布、在制计数、`SELECT status, last_seen_at, credential_id FROM agent_runtimes`。
# 三库拆分后 api 进程库没有这两张表（视图 0）→ /healthz 恒 `not_ready`（tables 报
# agent_tasks missing）、/health/realtime 恒 `db_error`，运维面看不出真实在制/在线数。
# 表归 runtime，SQL 只留本域；四条语句列序/谓词与原实现逐字一致，任意拓扑可用。

def health_task_rows_total() -> int:
    """agent_tasks 行数（readiness 的表存在性探活；表缺失时抛异常，由调用方判 not_ready）。"""
    row = read_one_any("health_task_rows_total")
    return int((row or [0])[0] or 0)


def health_task_status_counts() -> list[tuple]:
    """任务状态全量分布 `[(status, count), ...]`（不按 repo/org 过滤，运维诊断口径）。"""
    return [tuple(r) for r in read_all_any("health_task_status_counts")]


def health_task_inflight_count() -> int:
    """在制任务数（`status IN ('dispatched','running')`）。"""
    row = read_one_any("health_task_inflight_count")
    return int((row or [0])[0] or 0)


def health_runtime_rows() -> list[tuple]:
    """全部引擎行 `(status, last_seen_at, credential_id)`；在线/离线判定归调用方。"""
    return [tuple(r) for r in read_all_any("health_runtime_rows")]


# ---------- 业务采样器（insight/observability/__init__.collect_business_sampler）----------
#
# 归属：`configs/table_ownership.json` → agent_tasks / agent_runtimes 均归本域。
# 原实现在 insight 侧持 insight 进程库游标直发 4 条语句（`with db_lock: c = db.cursor()`，
# 每条各自 `try/except: pass`）。三库拓扑下 insight 库没有这两张表（视图 0）→ 4 条必
# 1146 并被吞成「队列/执行/卡住全 0、在线 0」，/metrics 上的业务 gauge 静默归零：
# 面板显示的是「业务停摆」而不是「采不到数」。表归本域，语句只留本域一份。

#
# 口径逐字照抄原语句（`COALESCE(agent_type,'unknown')` + `COUNT(*)` + 同一 GROUP BY），
# 四条在**同一个** `_any_cursor()` 上顺序执行 —— 单库/测试拓扑下就是一次 `db_lock`
# 持有（原实现也是一把锁内跑完四条），自有 DSN 下是同一条连接，保住「一次采样 = 一个
# 快照」的语义。单条失败只影响该条（该键返回空），与原来「每条独立吞异常」等价，
# 但不留静默 except：降级为 log.debug，其余三条照常出数。


def _sampler_source_counts(rows) -> dict[str, int]:
    """行 `[(agent_type, n), ...]` → `{source: n}`；空值归 `"unknown"`（原实现同口径）。

    原实现是 `queued_by_source[r[0] or "unknown"] = r[1]`：`COALESCE` 只把 NULL 变
    `'unknown'`，空串靠 Python 的 `or` 兜住，这里保持同一条归一规则与同行覆盖语义。
    """
    out: dict[str, int] = {}
    for r in rows or []:
        out[r[0] or "unknown"] = int(r[1] or 0)
    return out


def task_sampler_snapshot_any(stuck_cutoff: str) -> dict[str, Any]:
    """业务采样器一次取数（任意拓扑）：按 source 的任务计数 + 引擎行。

    返回 `{"queued": {...}, "running": {...}, "stuck": {...},
    "runtimes": [(status, last_seen_at, credential_id), ...]}`。

    `stuck_cutoff` 是 ISO 时间串，谓词 `started_at < ?` 与原实现同义（严格早于才算
    卡住，等值不算）。`runtimes` 复用已登记的 `health_runtime_rows`（同一语句、同列序），
    不在本域把同一语句登记两份。单条查询失败 → 该键为空（`{}` / `[]`）并落 log.debug，
    四条互不影响，调用方不必再为降级包 try/except。
    """
    snapshot: dict[str, Any] = {"queued": {}, "running": {}, "stuck": {}, "runtimes": []}
    plan = (("queued", "obs_sampler_task_queued", ()),
            ("running", "obs_sampler_task_running", ()),
            ("stuck", "obs_sampler_task_stuck", (str(stuck_cutoff or ""),)))
    with _any_cursor() as c:
        for key, name, params in plan:
            try:
                if params:
                    c.execute(_any_sql(name), params)
                else:
                    c.execute(_any_sql(name))
                snapshot[key] = _sampler_source_counts(c.fetchall())
            except Exception as e:  # noqa: BLE001 - 单条降级，不影响其余三条
                log.debug(f"obs sampler query {name} skipped: {e}")
        try:
            c.execute(_any_sql("health_runtime_rows"))
            snapshot["runtimes"] = [tuple(r) for r in (c.fetchall() or [])]
        except Exception as e:  # noqa: BLE001 - 引擎行缺失只影响在线数
            log.debug(f"obs sampler runtime rows skipped: {e}")
    return snapshot


# ---------- 可观测性「failed 空 result 占比」取数（insight/observability/failed_gap.py）----------
#
# 归属：`configs/table_ownership.json` → grape_runtime_db.events（本域）。
# 原实现在 insight 侧是双路径：`runtime_lib()` 可用（本域配了自有 DSN）→ 具名查询
# `count_events` / `query_events`；不可用 → insight 进程主库上直发 4 条 events SQL。
# 后者是单库兜底，也正是 insight 文件里跨域引用恒计 4 处的原因；而三库拓扑下
# insight 进程库没有 events（视图已退役 → 1146），4 条必失败并被外层 `except` 吞成
# 「全 0 + 空样本」——页面把「查不到」显示成「没有无头失败」，比报错更有害。

#
# 本组把两条路径合成**一条任意拓扑通道**（`_any_cursor`：自有 DSN 走 db_registry，
# 单库/测试拓扑回落进程主库），调用方不再需要 if/else，也不在 insight 里留 SQL。
# 口径逐字照抄原语句：
# - 只统计 `status='failed'`；repo_key 候选集由调用方给（可见仓库，已在 insight 侧算好）；
# - 真空 = `result IS NULL OR TRIM(result)=''`（TRIM 在 MySQL/SQLite 同义）；
# - legacy = `result LIKE '<prefix>%'`，前缀由调用方传，`%` 由本域拼（调用方不造 SQL）；
# - 样本列序 `seq, repo_key, event_type, agent_type, issue_id, result, created_at`、
# `ORDER BY seq DESC LIMIT ?`，与原语句同序。

# `{ph}` 按 repo_key 个数展开；语句文本固定在本模块，不接受 SQL/表名/列名入参。
_FAILED_GAP_QUERIES: dict[str, str] = {
    "failed_gap_total": (
        "SELECT COUNT(*) FROM events WHERE status='failed' AND repo_key IN ({ph})"),
    "failed_gap_empty": (
        "SELECT COUNT(*) FROM events WHERE status='failed' AND repo_key IN ({ph}) "
        "AND (result IS NULL OR TRIM(result)='')"),
    "failed_gap_legacy": (
        "SELECT COUNT(*) FROM events WHERE status='failed' AND repo_key IN ({ph}) "
        "AND result LIKE ?"),
    "failed_gap_samples": (
        "SELECT seq, repo_key, event_type, agent_type, issue_id, result, created_at "
        "FROM events WHERE status='failed' AND repo_key IN ({ph}) "
        "AND (result IS NULL OR TRIM(result)='' OR result LIKE ?) "
        "ORDER BY seq DESC LIMIT ?"),
}

#repo_key 候选集单批上限（SQLite 变量上限 / 超长语句保护；行集合与一次 IN 等价）。
_FAILED_GAP_KEY_CHUNK = 400


def _failed_gap_sql(name: str, count: int) -> str:
    """把 `{ph}` 展开成 count 个占位符；未登记名抛 KeyError（不静默退回任意 SQL）。"""
    sql = _FAILED_GAP_QUERIES.get(name)
    if sql is None:
        raise KeyError(f"unknown failed-gap query: {name}")
    return sql.replace("{ph}", ",".join(["?"] * max(0, int(count))))


def _failed_gap_keys(repo_keys) -> list[str]:
    """候选仓库集规整：丢空值、转字符串、保序（重复值由调用方保证不出现）。"""
    return [str(k) for k in (repo_keys or []) if k]


def failed_event_gap_counts_any(repo_keys, legacy_prefix: str = "[legacy]") -> dict[str, int]:
    """failed 事件的三个标量计数：{total_failed, empty_result, legacy}（任意拓扑）。

    空候选集返回全 0（原调用方在 `not repos` 时早退；这里兜住，避免 `IN ()` 语法错）。
    多块时逐块累加 —— 各块 repo_key 集合互斥，和等于一次 IN。
    """
    out = {"total_failed": 0, "empty_result": 0, "legacy": 0}
    keys = _failed_gap_keys(repo_keys)
    if not keys:
        return out
    like = f"{legacy_prefix}%"
    for start in range(0, len(keys), _FAILED_GAP_KEY_CHUNK):
        part = keys[start:start + _FAILED_GAP_KEY_CHUNK]
        n = len(part)
        with _any_cursor() as c:
            c.execute(_failed_gap_sql("failed_gap_total", n), tuple(part))
            out["total_failed"] += int((c.fetchone() or [0])[0] or 0)
            c.execute(_failed_gap_sql("failed_gap_empty", n), tuple(part))
            out["empty_result"] += int((c.fetchone() or [0])[0] or 0)
            c.execute(_failed_gap_sql("failed_gap_legacy", n), tuple(part) + (like,))
            out["legacy"] += int((c.fetchone() or [0])[0] or 0)
    return out


def failed_event_gap_samples_any(repo_keys, legacy_prefix: str = "[legacy]",
                                 limit: int = 20) -> list[tuple]:
    """最近「真空 + legacy」failed 事件样本（任意拓扑），按 seq 倒序、至多 limit 条。

    列序同上（调用方按下标取值）。`limit<=0` 返回空（等价原语句 `LIMIT 0`；路由层
    已把入参夹到 [1,100]，这里不再提升，避免放大样本数）。
    多块时每块先各取 limit 条，Python 合并后按 seq 倒序截断 —— 与一次 IN 等价。
    """
    lim = int(limit or 0)
    keys = _failed_gap_keys(repo_keys)
    if not keys or lim <= 0:
        return []
    like = f"{legacy_prefix}%"
    chunks = [keys[i:i + _FAILED_GAP_KEY_CHUNK]
              for i in range(0, len(keys), _FAILED_GAP_KEY_CHUNK)]
    rows: list[tuple] = []
    for part in chunks:
        with _any_cursor() as c:
            c.execute(_failed_gap_sql("failed_gap_samples", len(part)),
                      tuple(part) + (like, lim))
            rows.extend(tuple(r) for r in (c.fetchall() or []))
    if len(chunks) > 1:
        rows.sort(key=lambda r: int(r[0] or 0), reverse=True)
        rows = rows[:lim]
    return rows


_PR_LIFECYCLE_KEY_CHUNK = 400


def pr_lifecycle_rows_any(repo_keys, limit: int = 20000) -> list[tuple]:
    """PR 生命周期事件行（任意拓扑）：``(repo_key, event_type, created_at, payload, issue_id)``。

    按 seq 倒序取全局最新 ``limit`` 条；多块时每块先各取 limit 条，合并后统一按 seq 倒序
    截断（与 ``failed_event_gap_samples_any`` 同形，等价一次 IN）。**不设时间下界**：
    长期滞留 PR 的最后一条事件可能远早于近期事件，加存在期窗口会把它们整体扫出结果，
    调用方据此算出的年龄与在途状态一并失真。调用方按 ``(repo_key, pr_number)`` 归并出
    每 PR 的最新末态与首见时间。repo_key 候选集为空返回空。
    """
    keys = [str(k or "").strip() for k in (repo_keys or []) if str(k or "").strip()]
    if not keys:
        return []
    lim = max(1, int(limit))
    rows: list[tuple] = []
    parts = 0
    for start in range(0, len(keys), _PR_LIFECYCLE_KEY_CHUNK):
        part = keys[start:start + _PR_LIFECYCLE_KEY_CHUNK]
        parts += 1
        with _any_cursor() as c:
            c.execute(
                "SELECT seq, repo_key, event_type, created_at, payload, issue_id FROM events "
                "WHERE event_type IN ('pull_request_opened','pull_request_updated',"
                "'pull_request_merged','pull_request_closed') "
                "AND repo_key IN (" + ",".join("?" * len(part)) + ") "
                "ORDER BY seq DESC LIMIT ?",
                tuple(part) + (lim,))
            rows.extend(tuple(r) for r in (c.fetchall() or []))
    if parts > 1:
        rows.sort(key=lambda r: int(r[0] or 0), reverse=True)
        rows = rows[:lim]
    return [(r[1], r[2], r[3], r[4], r[5]) for r in rows]


# ── 账号注销前置检查：某批仓库的在制任务数（src/domains/mgmt/routes/grape_auth.py）──
# 背景：注销端点要回答「这些仓库上还有没有跑着的 Agent 任务」，原实现拿 kernel 进程主库
# 句柄（`session_manager.db` + `db_lock`）直发一条 COUNT。`agent_tasks` 归本域，三库
# 独立后 mgmt 进程库里没有它（视图 0）→ 1146；原语句没有 try，异常直接冒到端点，
# 表现为「注销 500」——只有单库拓扑一直能跑，所以测试与彩排都是绿的。
#
# 口径逐字保留：**不加** `is_active` / `user_id` / 时间窗谓词，也不改状态集合
# （`queued`/`dispatched`/`running` 三态，成功/失败/取消的历史任务不算在制）。

# `{ph}` 只按 repo_key 个数展开成占位符；语句文本固定在本模块，调用方只能传值列表，
# 不接受拼接 SQL / 表名 / 列名。
_INFLIGHT_TASK_QUERIES: dict[str, str] = {
    "inflight_task_count_by_repos": (
        "SELECT COUNT(*) FROM agent_tasks WHERE status IN ('queued','dispatched','running') "
        "AND repo_key IN ({ph})"),
}

#repo_key 候选集单批上限（SQLite 变量上限 / 超长语句保护；行集合与一次 IN 等价）。
_INFLIGHT_TASK_KEY_CHUNK = 400


def _inflight_task_sql(count: int) -> str:
    """把 `{ph}` 展开成 count 个占位符；未登记名抛 KeyError（不静默退回任意 SQL）。"""
    sql = _INFLIGHT_TASK_QUERIES.get("inflight_task_count_by_repos")
    if sql is None:
        raise KeyError("unknown inflight task query")
    return sql.replace("{ph}", ",".join(["?"] * max(0, int(count))))


def _inflight_repo_keys(repo_keys) -> list[str]:
    """候选仓库集规整：丢空值、转字符串、保序去重（COUNT 口径与重复键无关）。"""
    out: list[str] = []
    seen: set[str] = set()
    for k in (repo_keys or []):
        if not k:
            continue
        s = str(k)
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def inflight_task_count_any(repo_keys, chunk: int = _INFLIGHT_TASK_KEY_CHUNK) -> int:
    """这批仓库上的在制任务数（`queued`/`dispatched`/`running` 三态之和，任意拓扑）。

    空候选集返回 0（原调用方在 `not repo_keys` 时早退；这里兜住，避免 `IN ()` 语法错）。
    多块时逐块累加 —— 各块 repo_key 集合互斥，和等于一次 IN。调用方只需传值列表。
    """
    keys = _inflight_repo_keys(repo_keys)
    if not keys:
        return 0
    size = max(1, int(chunk or _INFLIGHT_TASK_KEY_CHUNK))
    total = 0
    for i in range(0, len(keys), size):
        part = keys[i:i + size]
        with _any_cursor() as c:
            c.execute(_inflight_task_sql(len(part)), tuple(part))
            total += int((c.fetchone() or [0])[0] or 0)
    return total


def event_issue_id_by_seq(repo_key: str, seq):
    """按 (仓库, 序号) 取事件关联的 issue_id；无行返回 None。"""
    with _any_cursor() as c:
        c.execute("SELECT issue_id FROM events WHERE repo_key=? AND seq=? LIMIT 1",
                  (repo_key, seq))
        return c.fetchone()


def first_online_runtime():
    """当前在线且健康的引擎 (id, name)，opencode/codearts 优先；无则 None。

    Issue #5294：开关开启（不识别本机引擎）时排除本机直连行（``credential_id=0``）。
    这是 A2A 派发 ``engine_id=0`` 自动选机的单一入口（``src/domains/runtime/a2a_dispatch.py``）——
    本机行在开关开启后已停止认领/执行，选中它等于把任务投进无人认领的黑洞，
    因此这里与派发池、场景预检同源收敛：选不到即返回 None，由调用方显式报
    engine_unavailable，绝不回退本机行。
    """
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    _excl = " AND credential_id<>0" if disable_recognize_local_engine() else ""
    with _any_cursor() as c:
        c.execute(
            "SELECT id, name FROM agent_runtimes WHERE status='online' AND healthy=1"
            f"{_excl} "
            "ORDER BY CASE name WHEN 'opencode' THEN 0 WHEN 'codearts' THEN 1 ELSE 2 END "
            "LIMIT 1")
        return c.fetchone()


def terminal_task_statuses() -> tuple[str, ...]:
    """任务终态词表（单源在 kernel.task_states，本域反向引用，见 Issue #2508 review）。"""
    from src.kernel.task_states import TERMINAL_TASK_STATUSES
    return tuple(TERMINAL_TASK_STATUSES)


def task_status_by_id(task_id: str) -> str:
    """任务当前状态；空串表示任务不存在或查询失败。

    kernel 的 token 判定需要「任务是否已终态」，但 agent_tasks 归本域，kernel
    不能直查（check-arch A11）：由 src/api 层通过本原语取值后传进去。
    """
    if not task_id:
        return ""
    try:
        with _any_cursor() as c:
            c.execute("SELECT status FROM agent_tasks WHERE id=? LIMIT 1", (task_id,))
            row = c.fetchone()
        return str(row[0] or "") if row else ""
    except Exception as e:
        log.warning(f"task_status_by_id failed id={task_id}: {e}")
        return ""


# ── G-02（A11 裁定 2026-11-17）：grape_t_cloud_sandboxes 归 runtime 后，mgmt 吊销链的写点 ──
# mgmt 凭据吊销时把该凭据名下沙箱行标记 orphaned（记录保留：用户去平台手动清理的对账
# 依据）。写发生在 runtime 归属表上，mgmt 进程不得直连——经本原语在 runtime 域内执行。

def mark_cloud_sandboxes_orphaned_by_provider(provider_id) -> int:
    """吊销级联：该 Provider 名下沙箱行 state='orphaned'、provider_id 清零（防悬空 JOIN）。

    返回受影响行数（0 = 该 Provider 无沙箱记录，吊销照常）。
    """
    with _any_cursor(write=True) as c:
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET state='orphaned', provider_id=0 "
            "WHERE provider_id=?",
            (provider_id,))
        return int(c.rowcount or 0)



# G-02 补充形态：mgmt user/db.py 的 uid 换锚/回填链需要与调用方**同一事务**读写凭据表
# （rebase 报表读旧 uid → 改绑 → 同事务提交，跨连接会读到陈旧快照， 实测测试缝
# 即此形态）。F1（守卫复检 201339604）：SQL 文本与执行面均留在 owner 域——导出**可调用
# 原语**（进 lib 注册面，`check_lib_query_names.py` 只认非下划线 callable），调用方游标
# 作参数传入以保同事务语义与 fixture 连接注入缝；mgmt 不再执行 runtime 表 SQL。
SQL_CREDENTIAL_UID_BY_ID = "SELECT credential_uid FROM runtime_credentials WHERE id=?"
SQL_CREDENTIAL_SET_UID = "UPDATE runtime_credentials SET credential_uid=? WHERE id=?"
SQL_CREDENTIAL_ID_UID_PAIRS = "SELECT id, credential_uid FROM runtime_credentials"


def credential_uid_by_id(cursor: Any, credential_id: int) -> str:
    """F1/A11：runtime_credentials 单行 credential_uid 读原语（调用方游标，同事务）。"""
    row = cursor.execute(SQL_CREDENTIAL_UID_BY_ID, (credential_id,)).fetchone()
    return (row[0] or "") if row else ""


def set_credential_uid(cursor: Any, credential_id: int, uid: str) -> None:
    """F1/A11：runtime_credentials credential_uid 写原语（调用方游标，同事务提交）。"""
    cursor.execute(SQL_CREDENTIAL_SET_UID, (uid, credential_id))


def credential_id_uid_pairs(cursor: Any) -> list[tuple]:
    """F1/A11：全表 (id, credential_uid) 对读原语（调用方游标，回填报表用）。"""
    return cursor.execute(SQL_CREDENTIAL_ID_UID_PAIRS, ()).fetchall()


# ── 引擎 uid 轨道维护（2026-11-18 跨域 import 批次 · mgmt.user）──────────────
# 迁移背景：runtime/routes/runtime.py 此前
# from src.domains.mgmt.user.db import ensure_credential_uid / rebase_engine_uid_references
# 属跨域 import 别域内部模块；而这两条链路碰的表（runtime_credentials /
# agent_runtimes / agent_type_runtime_pool / engine_capabilities / agent_tasks /
# task_messages / devops_agent_session / chat_agent_session）按
# `configs/table_ownership.json` **全归 runtime 域**。判定逻辑 + SQL 收到 owner 域
# 一份；mgmt.user.db 的同名函数退化为转发壳（保留既有 import 面与测试缝），
# 调用方照旧传自己的游标（runtime 进程内即 runtime 域连接，同事务语义不变）。
_ENGINE_UID_REF_TABLES = (
    # (表名, 计数键) —— 与 mgmt 侧历史口径逐项一致（）
    ("agent_type_runtime_pool", "pool_rows"),
    ("engine_capabilities", "capability_rows"),
    ("agent_tasks", "task_rows"),
    ("task_messages", "task_message_rows"),
    ("devops_agent_session", "devops_sessions"),
    ("chat_agent_session", "chat_sessions"),
)


def ensure_credential_uid(credential_id: int, cursor: Any = None) -> str:
    """确保凭据行有 credential_uid（UUIDv4，一次性终身不变）；未迁移旧库返回 ''。

    cursor 传入即复用调用方事务（注册链路：credential_uid → engine_uid 派生同事务，
    跨连接会读到陈旧快照）；不传则由本域自有 DSN 开事务。
    """
    from src.kernel.engine_uid import new_credential_uid

    def _ensure(c) -> str:
        existing = credential_uid_by_id(c, credential_id)
        if existing:
            return existing
        uid = new_credential_uid()
        set_credential_uid(c, credential_id, uid)
        return uid

    try:
        if cursor is not None:
            return _ensure(cursor)
        with db_registry.cursor("runtime") as c:
            return _ensure(c)
    except Exception:  # noqa: BLE001 旧库缺列=降级空串（与历史行为一致）
        return ""


def rebase_engine_uid_references(cursor: Any, old_uid: str, new_uid: str) -> dict:
    """单个 engine_uid 变更的引用轨道整体改绑（old_uid → new_uid），返回对账报告。

    引擎行 uid 改绑 + 池/能力/任务/消息/会话 uid 轨道同步，不留孤儿；缺列/缺表
    （未迁移旧库、历史 chat 专用库缺列）容错降级跳过。old_uid == new_uid 或任一
    为空 → no-op（幂等）。游标由调用方给，保证与调用点同事务。
    """
    report = {"engines_rebased": 0, "pool_rows": 0, "capability_rows": 0,
              "task_rows": 0, "task_message_rows": 0,
              "devops_sessions": 0, "chat_sessions": 0}
    old_uid = (old_uid or "").strip()
    new_uid = (new_uid or "").strip()
    if not old_uid or not new_uid or old_uid == new_uid:
        return report
    try:
        report["engines_rebased"] = rename_runtime_engine_uid(old_uid, new_uid, cursor=cursor)
    except Exception as _e:  # noqa: BLE001
        # 行 uid 改不动（唯一索引冲突/连接不可用）时不得再改绑引用轨道：
        # 否则引用指向 new_uid、行仍留 old_uid，身份轨道分叉且只剩一条 warning。
        # 保持旧映射原样返回，由调用方按报告处置（合并重复行或下轮重试）。
        log.warning(f"rebase_engine_uid_references agent_runtimes: {_e}")
        report["aborted"] = True
        return report
    for tbl, key in _ENGINE_UID_REF_TABLES:
        if not columns_exist(cursor, tbl, ("engine_uid",)):
            continue
        try:
            report[key] = cursor.execute(
                f"UPDATE {tbl} SET engine_uid=? WHERE engine_uid=?",
                (new_uid, old_uid)).rowcount
        except Exception as _e:  # noqa: BLE001
            log.warning(f"rebase_engine_uid_references {tbl}: {_e}")
    log.info("Issue #868 uid锚定改绑报告: " + json.dumps(report, ensure_ascii=False))
    return report


# ── 跨域常量再导出（2026-11-18）────────────────────────────────────────────
# insight 的告警求值（alerts.py / metric_rollup.py）要按 runtime 的失败判定口径
# 识别超时任务。此前两个文件各自 from ...engine.task_timeout import 这个字面量，
# 属跨域 import 别域内部模块（QA 顶层硬耦合清理项）。改为由 owner 域 public 提供，
# 调用方只依赖契约面；常量本体仍只有 task_timeout.py 一份，不复制。
def timeout_fail_signature() -> str:
    """超时失败的判定签名（供外域告警求值按同一口径识别超时任务）。

    实现在 runtime.engine.task_timeout.TIMEOUT_FAIL_SIGNATURE。以函数形式暴露而不是
    直接再导出常量：public 面只提供可调用入口（check_lib_query_names 亦按 def 登记）。
    """
    from src.domains.runtime.engine.task_timeout import TIMEOUT_FAIL_SIGNATURE as _sig

    return _sig


def require_credential(request: Request) -> int:
    """FastAPI 依赖：解析 Authorization 的 runtime 凭据，未授权抛 401。

    转发到 runtime.routes.runtime._require_credential（唯一实现），
    供 insight 等外域的端点直接用作 `Depends(...)`。

    ⚠️ 形参注解 `Request` 是契约的一部分，不可省略（本模块 `from __future__ import
    annotations` 下注解为字符串，FastAPI 靠模块全局名解析）：缺注解时 FastAPI 会把
    `request` 当成**必填 query 参数**，端点对任何请求都先返回 422（凭据校验根本
    没跑到），insight 的 POST /api/obs/logs/ingest 全量 422 即此故障形态。
    返回值为 runtime_credentials.id（int），未授权由实现抛 HTTPException(401)。
    """
    from src.domains.runtime.routes.runtime import _require_credential as _impl

    return _impl(request)


def exec_agent_task(exec_id, agent_task_id: str = "", started_at: str = "",
                    created_at: str = "") -> dict | None:
    """按执行记录解析对应 agent_tasks 行（返回 dict，不传游标 —— 符合 public 约定）。

    内部实现需要游标，这里自建连接调用后转成 dict 返回，调用方不再接触游标。
    关联语义见 runtime.engine.scheduler._get_exec_agent_task：
    agent_task_id 非空按主键直查，为空走受约束兜底。
    """
    from src.domains.runtime.engine.scheduler import _get_exec_agent_task as _impl
    # agent_tasks 归 runtime 域：调用方可能是 mgmt 进程（手动触发/管理台），
    # 进程库是 mgmt 库、没有该表 → 每次解析都刷 1146（实测启动扫描一批 68 条）。
    # 统一走 db_registry 的域游标：域路由 → runtime 连接；单库/本域 → 进程主库
    # （与历史行为一致，测试环境仍解析同一库）。
    from src.kernel.db_registry import cursor_for as _cursor_for

    with _cursor_for("runtime") as cur:
        row = _impl(cur, exec_id, agent_task_id, started_at, created_at)
        if not row:
            return None
        cols = [d[0] for d in (cur.description or [])]
    return dict(zip(cols, row)) if cols else None

# ── DevStage 云开发环境客户端（2026-11-18）──────────────────────────────────
# mgmt 的 /api/devstage 路由此前直接 `from src.domains.runtime.im.devstage_client
# import (...)` 一整套内部符号（含 _resolve_base_url / _request 两个私有函数），
# 属跨域 import 别域内部实现。改为由 owner 域 public 暴露最小集合。
#
# 注：该客户端的唯一消费方其实是 mgmt 路由本身，理想归宿是随功能迁到 mgmt 域；
# 在迁移前先用 public 收敛依赖方向（mgmt → runtime.public，而不是 → runtime.im.*）。
from src.domains.runtime.im.devstage_client import (  # noqa: E402
    DevStageError as DevStageError,
    _request as devstage_request,
    _resolve_base_url as devstage_base_url,
    list_environments as devstage_list_environments,
    create_environment as devstage_create_environment,
    start_environment as devstage_start_environment,
    stop_environment as devstage_stop_environment,
    delete_environment as devstage_delete_environment,
    list_specs as devstage_list_specs,
)

# ── 接管（takeover）服务门面（2026-11-18）──────────────────────────────────
# mgmt 的 /api/takeover 路由此前 `from src.domains.runtime.engine import takeover as svc`，
# 直接拿到 runtime 的内部服务模块并调用 12 个成员（含 _now_iso 私有函数），
# 属跨域 import 别域内部实现。这里按成员逐个转发，收敛依赖方向为
# mgmt → runtime.public（实现仍只有 runtime.engine.takeover 一份）。
from src.domains.runtime.engine import takeover as _takeover_impl  # noqa: E402

TakeoverError = _takeover_impl.TakeoverError


def takeover_active_status() -> str:
    """接管会话的「活跃」状态字面量（外域查询条件用，避免各写一份）。"""
    return _takeover_impl.ST_ACTIVE


def now_iso() -> str:
    """UTC ISO 时间戳，与 takeover 内部同一口径。"""
    return _takeover_impl._now_iso()


def same_user(sess_user_id, user: dict) -> bool:
    """接管会话归属校验（uuid / 历史整数 id 统一折算成字符串比较）。

    原路由里写 `int(sess["user_id"]) != int(user["id"])` —— D105 后账号 id 是 uuid，
    每次调用都 ValueError → 接管端点 500。判定实现归 runtime 域，外域只调这个门面。
    """
    return _takeover_impl._same_user(sess_user_id, user)
abort_takeover = _takeover_impl.abort_takeover
append_takeover_messages = _takeover_impl.append_takeover_messages
attach_client_session = _takeover_impl.attach_client_session
finish_takeover = _takeover_impl.finish_takeover
get_session = _takeover_impl.get_session
list_takeovers = _takeover_impl.list_takeovers
renew_takeover_session = _takeover_impl.renew_takeover_session
request_finish = _takeover_impl.request_finish
start_takeover = _takeover_impl.start_takeover
skipped_dispatch_count = _takeover_impl.skipped_dispatch_count
skipped_dispatch_counts = _takeover_impl.skipped_dispatch_counts
skipped_dispatch_message = _takeover_impl.skipped_dispatch_message
# 租约续期（progress/status/attach/renew 心跳）与运行代际围栏（409 stale_run）。
renew_takeover_lease = _takeover_impl.renew_takeover_lease
assert_run_generation = _takeover_impl.assert_run_generation

# ── 引擎实例 / 选择 / 健康派生门面（2026-11-18）──────────────────────────────
# 外域（mgmt 路由与 user.db、insight 看板与告警）此前直接
# from src.domains.runtime.engine.instances import instance_name
# from src.domains.runtime.engine.engine_select import query_engines
# from src.domains.runtime.engine.health import derive_runtime_health
# 逐个 import runtime 的内部实现模块（QA 跨域 import 清理项）。
# 这里按成员转发，依赖方向收敛为 外域 → runtime.public；实现仍只有 engine.* 一份。
# 转发体一律函数内 import：engine.* 在加载期会反向引用别域 public，顶层 import 会成环。


def canonical_engine(engine_name: str | None) -> str:
    """由引擎实例名推导规范引擎键（前缀最长匹配；未知 → opencode）。"""
    from src.domains.runtime.engine.instances import canonical_engine as _impl

    return _impl(engine_name)


def usage_retry_engine(engine_name: str | None) -> bool:
    """该引擎 usage 为空时是否值得短重试一次。"""
    from src.domains.runtime.engine.instances import usage_retry_engine as _impl

    return _impl(engine_name)


def to_display(name: str) -> str:
    """API 出口统一显示名转换（内部名 → 展示名）。"""
    from src.domains.runtime.engine.instances import to_display as _impl

    return _impl(name)


def engine_mounts_to_credential(credential_id, host_name: str | None,
                                cred_device_name: str | None) -> bool:
    """引擎是否挂载到某凭据的设备（与设备视图挂载逻辑同一口径）。"""
    from src.domains.runtime.engine.instances import engine_mounts_to_credential as _impl

    return _impl(credential_id, host_name, cred_device_name)


def instance_name(engine_type: str, device_name: str, credential_id) -> str:
    """派生唯一引擎实例名（`{display}-{device_suffix}`）。"""
    from src.domains.runtime.engine.instances import instance_name as _impl

    return _impl(engine_type, device_name, credential_id)


def derive_install_reason_code(reason) -> str:
    """把 backend_reason 自由文本收敛为前端 i18n 原因码（Issue #7586）。"""
    from src.domains.contracts.local.runtime_local import derive_install_reason_code as _derive
    return _derive(reason)


def derive_install_state(installed) -> str:
    """列表侧的安装态派生（``installed`` / ``missing``），与 ``engine_health_ok`` 同尺。

    只有显式 0 才是未安装：NULL（旧库/缺列）视同已安装，免得列表把「未知」报成
    「未安装」而调度侧仍可认领。
    """
    if installed is None:
        return "installed"
    try:
        return "missing" if not int(installed) else "installed"
    except (TypeError, ValueError):
        return "installed"


def resolve_instance_id(engine_name: str, scope: str | None = None) -> int | None:
    """按唯一引擎名解析 agent_runtimes.id。"""
    from src.domains.runtime.engine.instances import resolve_instance_id as _impl

    return _impl(engine_name, scope)


def scope_of_runtime(rid: int) -> str | None:
    """返回 runtime 行所属 scope（user/repo/global）。"""
    from src.domains.runtime.engine.instances import scope_of_runtime as _impl

    return _impl(rid)


def known_agent_roles() -> set[str]:
    """合法节点角色集合（KNOWN_AGENT_ROLES 的可调用门面，避免再导出常量）。"""
    from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as _roles

    return set(_roles)


def node_agent_role(node) -> str:
    """解析节点角色名（agent_type）——id 优先、tag 兜底。"""
    from src.domains.runtime.engine.engine_select import node_agent_role as _impl

    return _impl(node)


def node_matches_agent_role(node, role) -> bool:
    """节点是否匹配指定角色——id 优先、tag 兜底。"""
    from src.domains.runtime.engine.engine_select import node_matches_agent_role as _impl

    return _impl(node, role)


def precheck_scene(scene_id: str, repo_key: str = "", user: dict | None = None,
                   explicit: bool = True,
                   skip_terminal_sre: bool = False) -> dict:
    """场景可执行性预校验（只读；供 mgmt 下派场景目录复用同一把尺子）。"""
    from src.domains.runtime.scene_precheck import precheck_scene as _impl

    return _impl(scene_id, repo_key, user=user, explicit=explicit,
                 skip_terminal_sre=skip_terminal_sre)


def selector_candidate_engines(selector: dict, agent_type: str, repo_key: str = "",
                               user_id: int = 0) -> tuple:
    """selector 候选集 + 分层排除原因（入队即时校验）。"""
    from src.domains.runtime.engine.engine_select import selector_candidate_engines as _impl

    return _impl(selector, agent_type, repo_key, user_id)


def validate_selector_tags(tags, scene_values=None) -> str:
    """保存端 L1 语法校验（服务端为权威）。"""
    from src.domains.runtime.engine.engine_select import validate_selector_tags as _impl

    return _impl(tags, scene_values)


def load_engine_selection() -> dict:
    """读引擎选择配置；缺失/损坏回默认。"""
    from src.domains.runtime.engine.engine_select import load_engine_selection as _impl

    return _impl()


def engines_by_ids(engine_ids: list[int], repo: str, cfg: dict) -> list[dict]:
    """按 runtime_id 列表查引擎详情（含 scope/priority）。"""
    from src.domains.runtime.engine.engine_select import _engines_by_ids as _impl

    return _impl(engine_ids, repo, cfg)


def norm_repo(repo_key: str) -> str:
    """仓库标识归一化为 owner/repo。"""
    from src.domains.runtime.engine.engine_select import _norm_repo as _impl

    return _impl(repo_key)


def get_scene_engine_selector(scene_id: str, agent_type: str, repo_key: str = "",
                             user_id: int = 0) -> dict | None:
    """读场景 node 的 engine_selector。"""
    from src.domains.runtime.engine.engine_select import get_scene_engine_selector as _impl

    return _impl(scene_id, agent_type, repo_key, user_id)


def get_scene_pool_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0, issue_creator: str = "",
                              source_out: dict | None = None) -> str | None:
    """限定广播引擎列表（JSON 字符串，供 pool_engine_ids 使用）。

    Issue #3790：source_out（可选出参）透传 engine_select 的来源上抛契约，
    场景未在仓内 scene pool 登记时写入 pool_engine_source=scene_missing。
    """
    from src.domains.runtime.engine.engine_select import get_scene_pool_engine_ids as _impl

    return _impl(scene_id, agent_type, repo_key, user_id, issue_creator, source_out)


def resolve_default_engine(repo_key: str, agent_type: str = "") -> int | None:
    """托管默认选择：专属 → 全局 → 本机直连。"""
    from src.domains.runtime.engine.engine_select import resolve_default_engine as _impl

    return _impl(repo_key, agent_type)


def query_engines(repo_key: str, scope: str, agent_type: str = "",
                  username: str = "", user_id: int | str = 0) -> list[dict]:
    """某仓库在某档位的候选引擎（repo/global/local/user）。

    user scope：user_id 非空时按 owner_id 精确过滤（2026-11-20），
    owner_id 为空的存量行用 username 兜底。
    兼容旧行为：底层读失败吞异常返回空集。需要区分「查询失败/真空引擎」的
    调用方（#3857 口径）改用 query_engines_status。
    """
    from src.domains.runtime.engine.engine_select import query_engines as _impl

    return _impl(repo_key, scope, agent_type, username, user_id)


def query_engines_status(repo_key: str, scope: str, agent_type: str = "",
                         username: str = "", user_id: int | str = 0) -> dict:
    """query_engines 的结构化变体（PR #2865 QA round-6 F1，#3857 口径）。

    返回 ``{"engines": [...], "degraded": bool, "reason": str}``：
    底层 DB 读失败**上抛**并转为 degraded=True（reason=query_failed 或
    runtime_domain_unavailable），不再吞成空集——调用方（/chat/config）
    的降级置位对真实故障可达。engines 为该档候选列表。
    """
    from src.domains.runtime.engine import engine_select as _es

    try:
        engines = _es.query_engines(repo_key, scope, agent_type=agent_type,
                                    username=username, user_id=user_id,
                                    _raise_on_failure=True)
        return {"engines": engines, "degraded": False, "reason": ""}
    except Exception as _exc:
        reason = "query_failed"
        # QA round-7 F1：用本模块第 28 行的模块级 db_registry（engine_select
        # 只在函数内惰性 import，模块属性不存在——`_es.db_registry` 会抛
        # AttributeError 连内层 except 都接不住，两档分叉恒不可达）。
        try:
            db_registry.route_of("runtime")
        except db_registry.DomainUnavailable:
            reason = "runtime_domain_unavailable"
        except Exception:  # noqa: BLE001 - 仅分档探测，失败保持 query_failed
            pass
        # QA round-8 O2（降级留痕）：单档读失败必须有服务端 trace——
        # 旧行为底层至少有一条 warning，上抛改造后不得变静默。
        log.warning(f"query_engines_status({scope}) degraded ({reason}): {_exc}")
        return {"engines": [], "degraded": True, "reason": reason}


def cleanup_scene_engine_bindings(rid_list: list, commit: bool = True) -> int:
    """从所有活跃场景 nodes_json 中移除对 rid_list 引擎的绑定。"""
    from src.domains.runtime.engine.engine_select import cleanup_scene_engine_bindings as _impl

    return _impl(rid_list, commit)


def get_detached_engine_hints(scene_row_id: int = 0, runtime_ids: list | None = None,
                              repo_key: str = "") -> dict:
    """查询场景/引擎的被解绑提示信息（Issue #3909：返回 {hints, degraded, reason}）。

    表归 runtime 域，本包装层只做转发；实现内部按域取连接（`cursor_for("runtime")`），
    失败显式降级，不再把「查询失败」吞成空列表。
    """
    from src.domains.runtime.engine.engine_select import get_detached_engine_hints as _impl

    return _impl(scene_row_id, runtime_ids, repo_key)


def explain_engine_selection(repo_key: str, agent_type: str, scene_id: str = "",
                             user_id: int = 0, issue_creator: str = "") -> dict:
    """解释某 (repo, agent_type, scene) 的引擎候选与过滤全景。"""
    from src.domains.runtime.engine.engine_select import explain_engine_selection as _impl

    return _impl(repo_key, agent_type, scene_id, user_id, issue_creator)


def engine_health_ok(credential_id, status, healthy, installed, last_seen_at,
                     stale_seconds: int | None = None) -> bool:
    """引擎可达性判定的唯一真源（供 mgmt 只读消费，Issue #3508）。"""
    from src.domains.runtime.engine.health import engine_health_ok as _impl

    return _impl(credential_id, status, healthy, installed, last_seen_at, stale_seconds)


def derive_runtime_health(status: str, last_seen_at: str | None,
                          now: float | None = None) -> str:
    """在线态派生的唯一入口（status 为 agent_runtimes 在线态真源）。"""
    from src.domains.runtime.engine.health import derive_runtime_health as _impl

    return _impl(status, last_seen_at, now)


def probe_blocks_backend(engine_name: str, probe_status: str, error: str = "") -> bool:
    """探活结果是否表明引擎后端不可用（Issue #4228，复用 #3928 四态判定）。

    唯一判据在 ``backend_capability.status_from_probe``：``degraded``（spawn/模型
    不可达）与 ``unavailable``（命令缺失/自述未安装）属 :data:`BLOCKING_STATUSES`，
    即「引擎跑不了活」；``ok``/``pending``/``unknown``（未纳管引擎、探针自身异常）
    不阻断——不把「没探过」画成「离线」。dashboard 汇总改用本判据，禁止在
    insight 侧另抄一份 probe 状态黑名单（#1487 各拿一把尺子的根因）。
    """
    from src.domains.runtime.engine.backend_capability import (
        BLOCKING_STATUSES,
        status_from_probe,
    )

    return status_from_probe(engine_name, probe_status, error) in BLOCKING_STATUSES


_engines_by_ids = engines_by_ids
_norm_repo = norm_repo


# ── 仓库平台卡 / VCS 客户端门面（2026-11-18）─────────────────────────────────
# 外域（mgmt 路由与 user 域、contracts 本地适配）此前逐个
# from src.domains.runtime.vcs.platform_card import get_platform_card
# from src.domains.runtime.vcs.api_client import VcsApiClient
# 直接 import runtime 内部实现模块（QA 跨域 import 清理项）。
# 依赖方向收敛为 外域 → runtime.public；实现仍只有 vcs.* 一份。
# 转发体一律函数内 import：vcs 内部模块在加载期会反向引用 mgmt.public，顶层 import 会成环。


def get_platform_card(provider: str):
    """按 provider 取平台卡快照（未注册 → None；内存缓存 TTL 300s）。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card as _impl

    return _impl(provider)


def list_vcs_platforms() -> list[str]:
    """已注册（内置默认 + 表配置）的平台 provider 列表。"""
    from src.domains.runtime.vcs.platform_card import list_vcs_platforms as _impl

    return _impl()


def platform_scheme_from_endpoints(api_base: str, download_base: str = "") -> str:
    """按 api_base/download_base 的实际地址派生 http/https（PlatformCard.scheme 同一真源）。"""
    from src.domains.runtime.vcs.platform_card import scheme_from_endpoints as _impl

    return _impl(api_base, download_base)


def default_pat_create_url(dialect: str, host: str, scheme: str = "https") -> str:
    """平台 PAT 创建页默认链接（按方言/协议派生，供平台目录兜底）。"""
    from src.domains.runtime.vcs.platform_card import default_pat_create_url as _impl

    return _impl(dialect, host, scheme)


def platform_gates_workflow_write(provider: str) -> bool:
    """Issue #6174：该平台是否按凭据 scope 门禁 workflow 文件写（读平台卡 workflows_write）。"""
    from src.domains.runtime.vcs.platform_card import (
        platform_gates_workflow_write as _impl,
    )

    return _impl(provider)


def invalidate_platform_card_cache() -> None:
    """主动失效平台卡内存缓存（表配置写入后调用）。"""
    from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache as _impl

    return _impl()


def invalidate_scene_cache(scene_id: str = "", repo_key: str = "") -> None:
    """主动失效场景节点内存缓存（场景配置写入后由 mgmt 写路径调用）。"""
    from src.domains.runtime.pipeline.scene_cache import (
        invalidate_scene_cache as _impl,
    )

    return _impl(scene_id, repo_key)


def build_platform_card(provider: str, raw: dict):
    """由原始配置构建并校验平台卡（非法配置抛 PlatformCardError）。"""
    from src.domains.runtime.vcs.platform_card import build_platform_card as _impl

    return _impl(provider, raw)


def card_field_overrides(submitted: dict, card) -> dict:
    """管理面提交值与当前生效卡的字段差异（A2 覆盖层，只记变化过的键）。"""
    from src.domains.runtime.vcs.platform_card import card_field_overrides as _impl

    return _impl(submitted, card)


def compute_card_overrides(submitted: dict, current_json: str = "") -> dict:
    """管理面保存后该记的覆盖层（契约）：{provider: 提交整卡} + 现有 meta → 新覆盖。"""
    from src.domains.runtime.vcs.card_overrides import CardOverrides
    from src.domains.runtime.vcs.platform_card import base_platform_card as _base

    # prune_stale：升级后与新基线等价的旧覆盖一并清掉（否则"改了不生效"会一直留到人工清理）
    return (CardOverrides.from_json(current_json)
            .recompute(submitted, _base)
            .prune_stale(_base)
            .by_provider)


def platform_card_overrides_meta_key() -> str:
    """覆盖层 meta 契约键（调用方不必硬编码字符串）。"""
    from src.domains.runtime.vcs.card_overrides import META_KEY

    return META_KEY


def base_platform_card(provider: str):
    """不含管理面覆盖层的卡（管理面保存时的 diff 基线）。"""
    from src.domains.runtime.vcs.platform_card import base_platform_card as _impl

    return _impl(provider)


def module_for(provider: str):
    """取 provider 对应的 VCS 后端模块（providers 注册表口径）。"""
    from src.domains.runtime.vcs.providers import module_for as _impl

    return _impl(provider)


def pr_web_path(provider: str) -> str:
    """PR 网页路径段：复用 kernel 单一真源（卡能力位 + 方言缺省）。"""
    from src.kernel.repo_key import pr_path_segment
    return pr_path_segment(provider)


def hosting_full_flow_providers() -> list[str]:
    """声明支持托管全流程（HOSTING_FULL_FLOW）的 provider 列表。"""
    from src.domains.runtime.vcs.providers import _MODULES as _mods

    return sorted(p for p, m in _mods.items() if getattr(m, "HOSTING_FULL_FLOW", False))


def default_vcs_provider() -> str:
    """内置默认平台（平台卡声明序首）；不可用时返回空串。"""
    try:
        from src.domains.runtime.vcs.platform_card import _DEFAULT_CARDS_RAW as _raw

        return next(iter(_raw), "")
    except Exception:
        return ""


def native_issue_number(value):
    """issue 编号保持平台原生形态（int 平台返回 int；字符串 ident 平台返回 str）。"""
    from src.domains.runtime.vcs.api_client import _native_issue_number as _impl

    return _impl(value)


_native_issue_number = native_issue_number


# 对象存储 / 技能包缓存面：跨域调用方（mgmt、contracts）只能用这层转发，
# 不直接触达 runtime.storage 内部模块（storage 在加载期反向引用别域 public，顶层 import 会成环）
def get_storage():
    """取对象存储后端（未配置返回 None）。"""
    from src.domains.runtime.storage import get_storage as _impl

    return _impl()


def get_skill_storage():
    """取技能包对象存储后端（未配置返回 None）。"""
    from src.domains.runtime.storage import get_skill_storage as _impl

    return _impl()


def sanitize_storage_error_text(text, limit: int = 300) -> str:
    """Issue #4413 S5：存储错误文本脱敏（剔除 AK/SK/Signature/securityToken）+ 截断。"""
    from src.domains.runtime.storage import sanitize_error_text as _impl

    return _impl(text, limit=limit)


def storage_error_diagnostics(exc, limit: int = 300):
    """Issue #4413 S5：StorageError → 脱敏白名单诊断 dict（非 StorageError → None）。"""
    from src.domains.runtime.storage import storage_error_payload as _impl

    return _impl(exc, limit=limit)


def skill_key(scope: str, owner: str, skill_name: str, version: int | None = None,
              rand8: str | None = None) -> str:
    """生成技能 zip 对象键（与 storage 同一口径）。"""
    from src.domains.runtime.storage import skill_key as _impl

    return _impl(scope, owner, skill_name, version, rand8)


def zip_cache_get(object_key: str):
    """读磁盘 zip 缓存字节（未命中返回 None）。"""
    from src.domains.runtime.storage import zip_cache_get as _impl

    return _impl(object_key)


def zip_cache_get_with_hash(object_key: str):
    """读磁盘 zip 缓存字节 + 内容哈希 + skill_id（未命中返回 None）。"""
    from src.domains.runtime.storage import zip_cache_get_with_hash as _impl

    return _impl(object_key)


def zip_cache_put(object_key: str, data: bytes, content_hash: str = "",
                  skill_id: int = 0) -> None:
    """写入磁盘 zip 缓存（原子替换 + LRU 清理）。"""
    from src.domains.runtime.storage import zip_cache_put as _impl

    return _impl(object_key, data, content_hash, skill_id)


def mem_cache_invalidate(key: str) -> None:
    """失效单个内存缓存项。"""
    from src.domains.runtime.storage import mem_cache_invalidate as _impl

    return _impl(key)


def invalidate_skill_caches(object_key: str) -> None:
    """失效某个技能对象键相关的内存缓存。"""
    from src.domains.runtime.storage import invalidate_skill_caches as _impl

    return _impl(object_key)


def get_skill_zip_bytes(object_key: str, skill_name: str = ""):
    """取技能 zip 字节（缓存优先，回源后端）。"""
    from src.domains.runtime.storage import get_skill_zip_bytes as _impl

    return _impl(object_key, skill_name)


def skill_md_content(object_key: str, skill_name: str):
    """读技能包内 SKILL.md 文本（不存在返回 None）。"""
    from src.domains.runtime.storage import skill_md_content as _impl

    return _impl(object_key, skill_name)


def list_zip_sub_skills(zip_bytes: bytes, skill_name: str) -> list:
    """列出技能 zip 内的子技能。"""
    from src.domains.runtime.storage import list_zip_sub_skills as _impl

    return _impl(zip_bytes, skill_name)


def read_zip_sub_skill(zip_bytes: bytes, skill_name: str, sub_name: str):
    """读技能 zip 内指定子技能（不存在返回 None）。"""
    from src.domains.runtime.storage import read_zip_sub_skill as _impl

    return _impl(zip_bytes, skill_name, sub_name)


def rebuild_scene_skill_ref(market_id: int, nodes: list, scene_name: str = "",
                           repo_key: str = ""):
    """重建 scene_skill_ref（DELETE + INSERT）。"""
    from src.domains.runtime.storage.scene_sync import _rebuild_scene_skill_ref as _impl

    return _impl(market_id, nodes, scene_name, repo_key)


_rebuild_scene_skill_ref = rebuild_scene_skill_ref


_LAZY_CLASS_ATTRS = {
    "PlatformCard": ("src.domains.runtime.vcs.platform_card", "PlatformCard"),
    "PlatformCardError": ("src.domains.runtime.vcs.platform_card", "PlatformCardError"),
    "VcsApiClient": ("src.domains.runtime.vcs.api_client", "VcsApiClient"),
    "UsageCollector": ("src.domains.runtime.engine.usage_collect", "UsageCollector"),
}


def __getattr__(name: str):
    """PEP 562 懒导出类：`from src.domains.runtime.public import VcsApiClient` 可用。"""
    target = _LAZY_CLASS_ATTRS.get(name)
    if not target:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(target[0]), target[1])


# ── 引擎面（health / scorer / scheduler / executor / service）2026-11-18 ─────
# 外域（mgmt 路由与 user 域、insight 观测面）此前逐个
# from src.domains.runtime.engine.<mod> import <sym>
# 直接 import runtime 内部实现模块（QA 跨域 import 清理项）。
# 依赖方向收敛为 外域 → runtime.public；实现仍只有 engine.* 一份。
# 转发体一律函数内 import：engine 内部模块在加载期会反向引用别域 public，顶层 import 会成环。


def runtime_credential_id(runtime_id: int):
    """取 runtime 绑定的凭据 id（无绑定 → None）。"""
    from src.domains.runtime.engine.service import runtime_credential_id as _impl

    return _impl(runtime_id)


def probe_aishell_dsh_acp(cli_path: str) -> dict:
    """探测 aishell-dsh ACP 引擎可用性。"""
    from src.domains.runtime.engine.agent import _probe_aishell_dsh_acp as _impl

    return _impl(cli_path)


_probe_aishell_dsh_acp = probe_aishell_dsh_acp


def probe_hermes_acp(cli_path: str) -> dict:
    """探测 hermes ACP 引擎可用性（initialize + session/new + prompt 三步）。

    单源：与 worker 侧同一实现。insight 的 engine_probe 曾自带一份只发
    initialize 的浅探活 —— provider 侧错误（模型不存在等）只在 prompt 阶段
    暴露，于是控制台一路显示 ok 而 worker 报 fail（实测 112 次 fail 对 0 次）。
    """
    from src.domains.runtime.engine.agent import _probe_hermes_acp as _impl

    return _impl(cli_path)


_probe_hermes_acp = probe_hermes_acp


def discover_backends() -> list[dict]:
    """枚举已注册的 Agent 执行后端（含 installed/cli_path 探测结果）。"""
    from src.domains.runtime.agents.executor import discover_backends as _impl

    return _impl()


discover_runtimes = discover_backends


def usage_payload(u: dict, engine: str = "") -> dict:
    """用量事件字段归一的唯一入口（worker 侧与观测侧同一份）。"""
    from src.domains.runtime.engine.agent import _usage_payload as _impl

    return _impl(u, engine)


_usage_payload = usage_payload


def get_health_score(runtime_id: int, force_refresh: bool = False,
                     allow_compute: bool = True) -> dict:
    """runtime 健康分（缺省走 TTL 缓存）。

    allow_compute=False 供 mgmt 只读消费（Issue #3508）：查询路径不现算落表，
    避免 GET 请求向 runtime_health_scores 写脏行。
    """
    from src.domains.runtime.engine.health_scorer import get_health_score as _impl

    return _impl(runtime_id, force_refresh, allow_compute)


def reset_health(runtime_id: int) -> dict | None:
    """清空指定 runtime 的健康分累计。"""
    from src.domains.runtime.engine.health_scorer import reset_health as _impl

    return _impl(runtime_id)


def derive_local_runtime_health(installed: bool, healthy: bool) -> str:
    """本机引擎在线态派生（无 credential 的本地引擎）。"""
    from src.domains.runtime.engine.health import derive_local_runtime_health as _impl

    return _impl(installed, healthy)


def parse_dt(s: str) -> float | None:
    """解析 runtime 时间戳为 epoch 秒（不可解析 → None）。"""
    from src.domains.runtime.engine.health import parse_dt as _impl

    return _impl(s)


def apply_runtime_state(c, runtime_id: int, status: str, last_seen_at: str) -> None:
    """写 agent_runtimes 在线态（owner 域原语，调用方传自己的游标）。"""
    from src.domains.runtime.engine.health import apply_runtime_state as _impl

    return _impl(c, runtime_id, status, last_seen_at)


def aggregate_skill_consistency(days: int = 7) -> dict:
    """技能一致性聚合（观测面看板用）。"""
    from src.domains.runtime.engine.health import aggregate_skill_consistency as _impl

    return _impl(days)


def recover_engine(runtime_id: int, trigger: str = "manual", force: bool = False) -> dict:
    """engine 重挂载（readd）。"""
    from src.domains.runtime.engine.recovery import recover_engine as _impl

    return _impl(runtime_id, trigger, force)


def probe_local_engines(engines: list | None = None) -> list[dict]:
    """本机引擎探测（缺省枚举全部已注册后端）。"""
    from src.domains.runtime.engine.local_probe import probe_local_engines as _impl

    return _impl(engines)


def scan_local_skills() -> list[dict]:
    """扫描本机已装技能列表。"""
    from src.domains.runtime.engine.agent import _scan_local_skills as _impl

    return _impl()


def scan_local_skills_with_detail(engine_type: str) -> list[dict]:
    """扫描本机技能并带明细（按引擎类型）。"""
    from src.domains.runtime.engine.agent import _scan_local_skills_with_detail as _impl

    return _impl(engine_type)


_scan_local_skills = scan_local_skills
_scan_local_skills_with_detail = scan_local_skills_with_detail


def get_execution_mode() -> str:
    """当前执行模式（auto/direct/queue_remote）。"""
    from src.domains.runtime.engine.service import get_execution_mode as _impl

    return _impl()


def set_execution_mode(mode: str):
    """切换执行模式（owner 域校验 + 落库）。"""
    from src.domains.runtime.engine.service import set_execution_mode as _impl

    return _impl(mode)


def load_project_info(repo_key: str) -> tuple[dict, dict]:
    """取仓库 project-info（原始 + 派生）。"""
    from src.domains.runtime.engine.service import load_project_info as _impl

    return _impl(repo_key)


def build_project_info_files_index(files: dict, meta: dict | None = None) -> list[dict]:
    """project-info files 字典的列表投影（供按列表契约消费的调用方）。"""
    from src.domains.runtime.project_info.builder import build_files_index as _impl

    return _impl(files, meta)


def normalize_project_info_response(files: dict, meta: dict) -> tuple[dict, dict]:
    """project-info 读取侧补齐（旧基线缺 degraded_reason/fallback/sections_available）。"""
    from src.domains.runtime.project_info.builder import normalize_project_info_response as _impl

    return _impl(files, meta)


def detect_engine_model(name: str) -> str:
    """按引擎名推断默认模型。"""
    from src.domains.runtime.engine.engine_model import detect_engine_model as _impl

    return _impl(name)


async def trigger_task_now(task_id: int) -> dict:
    """立即触发一次任务调度（scheduler 单一入口）。"""
    from src.domains.runtime.engine.scheduler import trigger_task_now as _impl

    return await _impl(task_id)


def seed_official_skill_if_missing(skill_name: str, display_name: str, description: str,
                                   agent_type: str, skill_path: str) -> bool:
    """启动期补齐官方技能行（幂等；skill 表归 runtime 域）。"""
    from src.domains.runtime.storage.skill_sync import seed_official_skill_if_missing as _impl

    return _impl(skill_name, display_name, description, agent_type, skill_path)


async def trigger_task_now_with_params(task_id: int, params: dict | None = None) -> dict:
    """立即触发一次任务调度，并把本次参数注入 prompt（组织 AI 分析单次运行）。

    scheduler.trigger_task_now 是 async；本函数供 mgmt 域通过 public 调用。
    """
    from src.domains.runtime.engine.scheduler import trigger_task_now as _impl

    return await _impl(task_id, params or {})


def normalize_dedup_level(raw) -> str:
    """去重级别归一。"""
    from src.domains.runtime.engine.scheduler import normalize_dedup_level as _impl

    return _impl(raw)


def sanitize_dedup_note(raw) -> str:
    """去重备注清洗。"""
    from src.domains.runtime.engine.scheduler import sanitize_dedup_note as _impl

    return _impl(raw)


def sanitize_dedup_confirmed_by(raw) -> str:
    """去重确认人清洗。"""
    from src.domains.runtime.engine.scheduler import sanitize_dedup_confirmed_by as _impl

    return _impl(raw)


def dedup_auto_merge_allowed(dedup_level, dedup_confirmed: bool = False) -> bool:
    """自动合并门禁判定。"""
    from src.domains.runtime.engine.scheduler import dedup_auto_merge_allowed as _impl

    return _impl(dedup_level, dedup_confirmed)


def dedup_level_suspected() -> str:
    """疑似重复级别常量（常量不外露，包成函数以满足 lib 门禁登记口径）。"""
    from src.domains.runtime.engine.scheduler import DEDUP_LEVEL_SUSPECTED

    return DEDUP_LEVEL_SUSPECTED


def columns_exist(cursor, table: str, cols: tuple) -> bool:
    """判断表的列是否齐备（cursor 由调用方提供）。"""
    from src.domains.runtime.engine.refs_reconcile import columns_exist as _impl

    return _impl(cursor, table, cols)


def session_uid_mirror_sql(tbl: str) -> str:
    """session uid 镜像 SQL 片段（SQL 归 owner 域产出）。"""
    from src.domains.runtime.engine.refs_reconcile import session_uid_mirror_sql as _impl

    return _impl(tbl)


def reconcile_for_caller(caller_cursor, runtime_ids: list, keep_id: int, reason: str = "",
                         commit: bool = True) -> dict:
    """按调用方游标做 runtime 引用归并。

    commit=False（QA CS5-16）：调用方事务内调用，改绑写不自行提交；
    默认 True 与既有调用点语义不变。
    """
    from src.domains.runtime.engine.refs_reconcile import reconcile_for_caller as _impl

    return _impl(caller_cursor, runtime_ids, keep_id, reason, commit=commit)


def backend_registered(name: str) -> bool:
    """后端是否已注册（替代直接 import 注册表对象 _BACKENDS）。"""
    from src.domains.runtime.agents.executor import _BACKENDS

    return name in _BACKENDS


# ── IM 渠道安装 / 引擎 / 通知门面（2026-11-18 跨域 import 批次 runtime.im）──────
# 外域（mgmt 路由 im/agents/feishu_onboard/feishu_card/settings，insight 告警）此前
# 直接 import runtime.im 的内部模块：
# from src.domains.runtime.im.engine_wiring import _connect, default_db_path, ...
# from src.domains.runtime.im import outbox as OB / notify as _notify
# from src.domains.runtime.im.adapters.dingtalk.cards import DingtalkCardClient ...
# 依赖方向改为 外域 → runtime.public；实现仍只有 runtime.im 一份。
# 转发体一律函数内 import：runtime.im.* 在加载期会反向引用别域 public，顶层 import 成环。

#
# 注：grape_t_channel_installation 归属 mgmt（configs/table_ownership.json）。钉库分支
# （GRAPE_IM_DB_NAME）已删除：engine_wiring 的读/写统一走 mgmt public 的
# installation_*_any 原语族（连接与拓扑判定单点在 mgmt _any_cursor），写路径经
# cross_write W2 通道提交幂等意图；im_db_connection() 仅供 IM 域自身连接
# （游标/outbox 等）。


def im_db_connection():
    """IM 共享域库连接（跨进程同库口径；调用方负责 close()）。

    返回连接而非行对象：调用方需要在同库内做「查-改-提交」事务（安装行归属 mgmt），
    public 无法在不引入跨库事务的前提下替它包成一个纯查询函数。
    """
    from src.domains.runtime.im.engine_wiring import _connect, default_db_path as _path

    return _connect(_path())


def engine_mode() -> str:
    """IM 引擎模式（on | off，data/im_engine_mode 优先）。"""
    from src.domains.runtime.im.engine_wiring import engine_mode as _impl

    return _impl()


def feishu_api(app_id: str = ""):
    """按 app_id 取（进程内缓存的）飞书 Async 客户端。"""
    from src.domains.runtime.im.engine_wiring import feishu_api as _impl

    return _impl(app_id)


def get_active_installation(scope: str = "user", *, owner_user_id: str = "", repo_key: str = "",
                            channel_type: str = "", app_id: str = "") -> dict | None:
    """读 IM 渠道活跃安装（返回 dict，不含游标）；无则 None。"""
    from src.domains.runtime.im.engine_wiring import get_active_installation as _impl

    return _impl(scope, owner_user_id=owner_user_id, repo_key=repo_key,
                 channel_type=channel_type, app_id=app_id)


def sync_installation(scope: str, *, owner_user_id: str = "", repo_key: str = "",
                      app_id: str = "", app_secret: str = "", channel_type: str = "feishu",
                      extra_config: dict | None = None) -> bool:
    """UI 保存/换 app 的安装写入口（幂等 upsert，active）。"""
    from src.domains.runtime.im.engine_wiring import sync_installation as _impl

    return _impl(scope, owner_user_id=owner_user_id, repo_key=repo_key, app_id=app_id,
                 app_secret=app_secret, channel_type=channel_type, extra_config=extra_config)


def revoke_installation(scope: str, *, owner_user_id: str = "", repo_key: str = "",
                        app_id: str = "", channel_type: str = "feishu") -> bool:
    """UI 解绑/换 app：安装行置 revoked。"""
    from src.domains.runtime.im.engine_wiring import revoke_installation as _impl

    return _impl(scope, owner_user_id=owner_user_id, repo_key=repo_key, app_id=app_id,
                 channel_type=channel_type)


def resolve_engine():
    """本进程 IM 引擎（4 进程口径：只有持有引擎的进程返回实例，其余 None）。"""
    from src.domains.runtime.im.notify import resolve_engine as _impl

    return _impl()


def notify_stats() -> dict:
    """通知扇出计数（全渠道）。"""
    from src.domains.runtime.im.notify import stats as _impl

    return _impl()


async def notify_user(user_id: int, kind: str, text: str, *, repo_key: str = "",
                      issue_number: int = 0, conv_id: str = "", targets=None,
                      engine=None, dedupe: bool = True) -> dict:
    """主动通知该用户的全部已连接渠道（每渠独立成败）。"""
    from src.domains.runtime.im.notify import notify_user as _impl

    return await _impl(user_id, kind, text, repo_key=repo_key, issue_number=issue_number,
                       conv_id=conv_id, targets=targets, engine=engine, dedupe=dedupe)


def schedule_notify(user_id, kind: str, text: str, **kw) -> bool:
    """通知（跨域契约：其他域只能经本函数发站内信/IM）。

    Issue #3469 F：邮箱不可投递时的降级通道。有事件循环时 fire-and-forget，
    没有时**同步入队**；返回值表示是否真的产生了通知动作（调用方不得再假定成功）。
    """
    from src.domains.runtime.im.notify import schedule_notify as _impl

    return bool(_impl(user_id, kind, text, **kw))


def outbox_counts() -> dict:
    """通知 outbox 计数（按状态）。"""
    from src.domains.runtime.im.outbox import counts as _impl

    return _impl()


def outbox_recent_undelivered(limit: int = 20) -> list:
    """最近未送达的 outbox 行（dict 列表）。"""
    from src.domains.runtime.im.outbox import recent_undelivered as _impl

    return _impl(limit=limit)


def outbox_list_rows(status: str = "", limit: int = 50) -> list:
    """outbox 明细（可按状态筛，倒序）。"""
    from src.domains.runtime.im.outbox import list_rows as _impl

    return _impl(status=status, limit=limit)


def outbox_get_row(out_track_id: str) -> dict | None:
    """按 out_track_id 取 outbox 行。"""
    from src.domains.runtime.im.outbox import get_row as _impl

    return _impl(out_track_id)


def outbox_requeue_for_retry(out_track_id: str) -> bool:
    """手动重发：failed/expired → pending。"""
    from src.domains.runtime.im.outbox import requeue_for_retry as _impl

    return _impl(out_track_id)


def notify_pref_allow(user_id, repo_key: str = "", kind: str = "task") -> tuple[bool, str]:
    """偏好判定（单一收口函数）：返回 (allowed, deciding_layer)。"""
    from src.domains.runtime.im import notify_pref

    return notify_pref.allow(user_id, repo_key, kind)


def notify_pref_get(user_id) -> dict:
    """读取用户全局偏好与仓库覆盖列表。"""
    from src.domains.runtime.im import notify_pref

    return notify_pref.get_prefs(user_id)


def notify_pref_get_repo(user_id, repo_key: str) -> dict:
    """读取指定仓库的覆盖行与合并后生效状态。"""
    from src.domains.runtime.im import notify_pref

    return notify_pref.get_repo_pref(user_id, repo_key)


def notify_pref_put(user_id, fields: dict, repo_key: str = "") -> dict:
    """写入显式指定字段（未传字段保持未指定/NULL）。"""
    from src.domains.runtime.im import notify_pref

    return notify_pref.put_prefs(user_id, fields, repo_key)


def notify_pref_delete_repo(user_id, repo_key: str) -> bool:
    """删除仓库覆盖行，回落到全局偏好。"""
    from src.domains.runtime.im import notify_pref

    return notify_pref.delete_repo_pref(user_id, repo_key)


def notify_pref_normalize_repo_key(repo_key: str) -> str:
    """校验并规范化仓库覆盖键（空/超长/路径非法抛 ValueError）。"""
    from src.domains.runtime.im import notify_pref

    return notify_pref.normalize_repo_key(repo_key)


def channel_health_rows() -> list:
    """渠道健康快照（Issue #3799）：paused / last_pause_at / next_retry_at / 告警态。

    管理台渠道卡片与告警面板的**唯一读口**（表 owner=runtime，跨域只能走本函数）。
    """
    from src.domains.runtime.im.channel_health import health_rows as _impl

    return _impl()


def channel_recover_channel(installation_id: str, action: str, engine=None) -> dict:
    """人工恢复入口（Issue #3799）：`relogin / clear_pause / retry_now`。

    返回 `{ok, action, installation_id, reason, health}`；无引擎的进程返回
    `engine_unavailable`（不改状态，不假装成功）。
    """
    from src.domains.runtime.im.channel_health import recover_channel as _impl

    return _impl(installation_id, action, engine=engine)


def dingtalk_card_client(app_id: str, app_secret: str):
    """构造钉钉互动卡片实例客户端。"""
    from src.domains.runtime.im.adapters.dingtalk.cards import DingtalkCardClient as _C

    return _C(app_id, app_secret)


def new_out_track_id(seed: str = "") -> str:
    """生成 out_track_id（跨进程幂等键）。"""
    from src.domains.runtime.im.adapters.dingtalk.cards import new_out_track_id as _impl

    return _impl(seed)


def set_card_mode_file(enabled: bool) -> str:
    """写钉钉卡片模式开关文件，返回写入值。"""
    from src.domains.runtime.im.adapters.dingtalk.cards import set_card_mode_file as _impl

    return _impl(enabled)


def installation_fingerprint(cfg: dict) -> str:
    """安装 config 指纹（与 IM 引擎扫描同一口径）。"""
    from src.domains.runtime.im.engine.supervisor import fingerprint as _impl

    return _impl(cfg)


def parse_card_action(event_data: dict) -> dict | None:
    """解析飞书卡片回调（兼容直接 POST 与 WS 两种格式）。"""
    from src.domains.runtime.im.feishu_async import _parse_card_action as _impl

    return _impl(event_data)


def feishu_client():
    """构造飞书 Async 客户端（调用方自行 close）。"""
    from src.domains.runtime.im.feishu_async import FeishuAsync as _C

    return _C()


def bot_context(app_id: str = "", app_secret: str = "", bot_type: str = "chat_bot", name: str = ""):
    """构造单 Bot 隔离上下文。"""
    from src.domains.runtime.im.feishu_async import BotContext as _C

    return _C(app_id=app_id, app_secret=app_secret, bot_type=bot_type, name=name)


def set_gitcode_nickname(user_id, nickname: str) -> None:
    """写 GitCode 昵称（channel_directory 单一权威访问层）。"""
    from src.domains.runtime.im.channel_directory import set_gitcode_nickname as _impl

    return _impl(user_id, nickname)


# ── 云沙箱 adapter / 引擎注册表只读面（mgmt 管理面消费，2026-11-18 跨域收敛）──
# 管理面（mgmt.routes.settings / sandbox_admin）原来直接 import runtime.agents.sandbox.*
# 的内部模块。这里给等价原语，转发体一律函数内 import（内部模块加载期会反向引用别域）。
def get_cloud_registry() -> dict:
    """云沙箱平台 → Provider 类映射。"""
    from src.domains.runtime.agents.sandbox.backends import get_cloud_registry as _impl

    return _impl()


def get_adapter(platform: str):
    """取平台 adapter 实例；未注册平台返回 None。"""
    from src.domains.runtime.agents.sandbox.backends import get_adapter as _impl

    return _impl(platform)


def get_all_adapters() -> list:
    """全部 adapter 实例（本地 + 云）。"""
    from src.domains.runtime.agents.sandbox.backends import get_all_adapters as _impl

    return _impl()


def get_cloud_platforms() -> list[str]:
    """支持的云沙箱平台名列表。"""
    from src.domains.runtime.agents.sandbox.backends import get_cloud_platforms as _impl

    return _impl()


def default_registry() -> Any:
    """平台 → Provider 工厂映射（只读快照）。"""
    from src.domains.runtime.agents.sandbox.backends import default_registry as _impl

    return _impl()


def engine_types() -> list[str]:
    """云沙箱支持的引擎类型（ENGINE_REGISTRY 的键，保持注册顺序）。"""
    from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY

    return list(ENGINE_REGISTRY.keys())


def has_engine_type(engine_type: str) -> bool:
    """引擎类型是否已注册（严格比对，不含 "common" 兜底）。"""
    from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY

    return engine_type in ENGINE_REGISTRY


def engine_plugins_info() -> list[dict]:
    """引擎插件摘要（JSON 友好）：engine_type / display_name / installable。"""
    from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY

    return [
        {
            "engine_type": et,
            "display_name": et,
            "installable": bool(getattr(plugin.installer, "install_cmd", "")),
        }
        for et, plugin in sorted(ENGINE_REGISTRY.items())
    ]


def invalidate_cache(backend_name: str | None = None) -> None:
    """失效沙箱网络访问规则缓存（白名单 CRUD 后调用）。"""
    from src.domains.runtime.agents.sandbox.whitelist import invalidate_cache as _impl

    return _impl(backend_name)


def refresh_whitelist_cache() -> None:
    """刷新城墙域名白名单内存缓存（不直接暴露 _WhitelistCache 类）。"""
    from src.domains.runtime.agents.sandbox.isolation.network import _WhitelistCache

    _WhitelistCache.get().refresh()


# ── 沙箱审计只读查询面（mgmt 管理面跨进程消费）────────────────────────────
# 管理进程不初始化沙箱组件（init_sandbox_components 会建 runtime 属主表），只按写侧
# 发布的路径事实读 JSONL。失败分类在这里定型，调用方不必知道 runtime 内部异常类型。


class AuditQueryError(Exception):
    """只读审计查询失败。

    reason 区分两种「查不到」的原因——二者都与「该任务无审计事件」不同：
    - path_unpublished：写侧未发布路径事实（读写两侧不在同一文件系统）；
    - log_unreadable：事实中的路径不可达或内容不可读。
    """

    def __init__(self, reason: str, message: str, path: str = ""):
        super().__init__(message)
        self.reason = reason
        self.path = path


def readonly_sandbox_audit_events(task_id: str) -> list[dict]:
    """只读查询沙箱审计记录（不建目录、不生成密钥、不起写线程）。"""
    from src.domains.runtime.agents.sandbox.bootstrap import get_readonly_sandbox_audit as _impl

    return _readonly_audit_events(_impl, task_id)


def readonly_external_api_audit_events(task_id: str) -> list[dict]:
    """只读查询外部 API 审计记录。"""
    from src.domains.runtime.agents.sandbox.bootstrap import (
        get_readonly_external_api_audit as _impl,
    )

    return _readonly_audit_events(_impl, task_id)


def _readonly_audit_events(get_audit, task_id: str) -> list[dict]:
    from src.domains.runtime.agents.sandbox.audit import AuditLogUnreadable
    from src.domains.runtime.agents.sandbox.bootstrap import AuditPathUnpublished

    try:
        audit = get_audit()
    except (AuditPathUnpublished, OSError) as e:
        raise AuditQueryError("path_unpublished", str(e))
    try:
        return audit.get_events_by_task(task_id)
    except AuditLogUnreadable as e:
        raise AuditQueryError("log_unreadable", str(e), getattr(audit, "path", ""))


def is_plugin_mode() -> bool:
    """当前管线模式是否为 plugin（plugin/legacy 二选一）。"""
    from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode as _impl

    return _impl()


# ── 组织下派/上下文场景的跨域写口（A10/A11 整改，2026-11-19）──────────────
# mgmt 的组织编排需要终止子任务、重触发流水线、把正文写 OBS、复用代码仓
# git 工作副本。此前直接 import runtime 内部实现（issue_cancel / engine.service /
# event_pipeline / storage / engine.repogit 私有函数），跨域契约隐式化。
# 这里收敛为 public 具名入口，实现仍只有一份；调用方只依赖本模块。


def cancel_issue_core(issue_id, *, user_id=None):
    """取消一个 Issue 及其在途/未完成任务（与 runtime 内部同语义）。"""
    from src.domains.runtime.issue_cancel import cancel_issue_core as _impl

    return _impl(issue_id, user_id=user_id)


def cancel_task(task_id) -> None:
    """把指定 agent 任务置为 cancelled（引擎侧取消入口）。"""
    from src.domains.runtime.engine.service import cancel_task as _impl

    return _impl(task_id)


def cancel_direct_task(seq: int) -> bool:
    """取消排队/运行中的 direct 任务（按事件 seq）。"""
    from src.domains.runtime.pipeline.event_pipeline import cancel_direct_task as _impl

    return _impl(seq)


def run_pipeline(raw_body: bytes, headers: dict, account: str = "",
                 repo_key_override: str = "", replay: bool = False,
                 defer_rate_limited: bool = False) -> dict:
    """事件处理管道入口（内部触发场景复用，Issue #2118 重试路径）。

    ``defer_rate_limited`` 原样透传实现层：收件箱消费侧按签名探测该参数来决定
    「限流命中是延后还是丢弃」，门面少透一个参数就会让延后静默退回丢弃。
    """
    from src.domains.runtime.pipeline.event_pipeline import run_pipeline as _impl

    return _impl(raw_body, headers, account=account,
                 repo_key_override=repo_key_override, replay=replay,
                 defer_rate_limited=defer_rate_limited)


def run_git(args: list, token: str = "", timeout: int = 900,
            scheme: str = "x_access_token"):
    """以平台鉴权方式执行 git 命令（返回 CompletedProcess 或 None）。"""
    from src.domains.runtime.engine.repogit import _run_git as _impl

    return _impl(args, token=token, timeout=timeout, scheme=scheme)


def clone_auth_scheme_for(repo_key: str) -> str:
    """仓库 clone 使用的鉴权注入方案标识（gitcode/github 各有口径）。"""
    from src.domains.runtime.engine.repogit import _clone_auth_scheme_for as _impl

    return _impl(repo_key)


def storage_save_bytes(obs_key: str, data: bytes) -> bool:
    """写对象存储；未配置存储后端时返回 False（调用方降级本地）。"""
    from src.domains.runtime.storage import get_storage

    storage = get_storage()
    if storage is None:
        return False
    storage.save_bytes(obs_key, data)
    return True


def storage_delete_object(obs_key: str) -> bool:
    """删除对象存储对象（幂等）；未配置存储后端时返回 False。"""
    from src.domains.runtime.storage import get_storage

    storage = get_storage()
    if storage is None:
        return False
    storage.delete_object(obs_key)
    return True


def reconcile_pipeline_progress(limit: int = 200,
                                lookback_hours: float | None = None) -> dict:
    """确定性流水线推进对账（跨域契约口）。

    供 mgmt 侧 patrol / 手动接口调用：任务 completed 但 Issue.stage 未前进时，
    按场景 next/handoff 幂等推进。实现见 runtime 域 ``pipeline_reconcile``；
    本函数是对外契约面，调用方不得直接 import 域内部模块（H3）。
    """
    from src.domains.runtime.engine.pipeline_reconcile import (
        reconcile_pipeline_progress as _impl,
    )

    # 契约口自带上限：手动入口可传大值，但单轮扫描不应无界占用 runtime 域。
    bounded = max(1, min(int(limit or 200), 500))
    return _impl(limit=bounded, lookback_hours=lookback_hours)


def get_issue_skip_terminal_sre(repo_key: str, issue_number) -> bool:
    """runtime 域读口：组织下派子单是否跳过末尾 SRE。"""
    from src.domains.runtime.issues_center import get_issue_skip_terminal_sre as _impl

    return bool(_impl(repo_key, issue_number))


def set_issue_skip_terminal_sre(repo_key: str, issue_number, skip: bool = True) -> None:
    """组织下派：写入子 Issue 的末尾 SRE 跳过标记（runtime 域写口）。"""
    from src.domains.runtime.issues_center import set_issue_skip_terminal_sre as _impl

    _impl(repo_key, issue_number, bool(skip))


async def create_task_via_issue(body: dict, user: dict | None = None) -> dict:
    """统一建单契约口（mgmt 组织下派等跨域调用；内部走 runtime issues_center）。"""
    from src.domains.runtime.issues_center import (
        TaskCreateBody,
        create_task_via_issue as _impl,
    )

    return await _impl(TaskCreateBody(**(body or {})), user=user or {})


def finalize_org_issue_aggregation(dispatch: dict, targets: list[dict],
                                   terminal_status: str, **kwargs) -> dict:
    """组织 Issue 聚合收口契约口（mgmt 下派 sweeper 跨域调用）。"""
    from src.domains.runtime.issues_center import (
        finalize_org_issue_aggregation as _impl,
    )

    return _impl(dispatch, targets, terminal_status, **kwargs)


def get_issue_task_digests(repo_key: str, issue_id: str = "",
                           agent_types: tuple = ("coding", "qa", "sre", "issue", "vod"),
                           limit: int = 3) -> list[dict]:
    """任务结构化产出摘要契约口（组织聚合回填）。"""
    from src.domains.runtime.event_store import get_issue_task_digests as _impl

    return _impl(repo_key, issue_id, agent_types=agent_types, limit=limit)


def get_latest_task_digest(repo_key: str, issue_id: str = "",
                           task_id: str = "") -> dict:
    """单任务结构化产出摘要契约口（组织聚合回填）。"""
    from src.domains.runtime.event_store import get_latest_task_digest as _impl

    return _impl(repo_key, issue_id, task_id=task_id)


def update_event_status(seq: int, status: str, result: str = "",
                        exit_code: int | None = None):
    """事件状态写契约口（mgmt 取消/重试目标时跨域写）。"""
    from src.domains.runtime.event_store import update_event_status as _impl

    return _impl(seq, status, result=result, exit_code=exit_code)


def trigger_org_aggregate(dispatch: dict, targets: list[dict] | None,
                          terminal_status: str) -> dict:
    """组织批次终态 → 幂等持久化聚合重排事件（跨域契约口）。"""
    from src.domains.runtime.a2a_aggregate import (
        trigger_org_aggregate as _impl,
    )

    return _impl(dispatch, targets, terminal_status)


# ── A8 读侧统一口径（架构守护 Medium#4 整改 2026-11-28）─────────────────
# API 聚合层（pipeline_status）不得再直连 engine 私有模块；终态语义读侧符号
# 在此透出，engine 内部重构只改本文件的 import 即可保持 API 稳定。

def terminal_fields(*args, **kwargs):
    """运行时终态三元组（finish_reason/terminal/stalled）读侧透出。"""
    from src.domains.runtime.engine.finish_reason import terminal_fields as _impl

    return _impl(*args, **kwargs)


def terminal_text_of(value) -> str:
    """finish_reason 文案（text_of）读侧透出。"""
    from src.domains.runtime.engine.finish_reason import text_of as _impl

    return _impl(value)


def completion_mismatch(*args, **kwargs):
    """completed 截断/超时失配判定读侧透出。"""
    from src.domains.runtime.engine.finish_reason import (
        completion_mismatch as _impl,
    )

    return _impl(*args, **kwargs)


def blocked_error_codes() -> frozenset:
    """阻塞类错误码集合（BLOCKED_ERROR_CODES）读侧透出。"""
    from src.domains.runtime.engine.stall_observe import (
        BLOCKED_ERROR_CODES as _impl,
    )

    return _impl



def stall_compute_progress_snapshot(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        compute_progress_snapshot as _impl,
    )

    return _impl(*args, **kwargs)


def stall_evaluate(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import evaluate_stall as _impl

    return _impl(*args, **kwargs)


def stall_effective_threshold(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        effective_threshold as _impl,
    )

    return _impl(*args, **kwargs)


def stall_threshold_sec(*args, **kwargs):
    from src.domains.runtime.engine.stall_observe import (
        stall_threshold_sec as _impl,
    )

    return _impl(*args, **kwargs)


def stall_observe_enabled() -> bool:
    from src.domains.runtime.engine.stall_observe import (
        stall_observe_enabled as _impl,
    )

    return _impl()


def result_looks_like_question(text) -> bool:
    """形态②「结果含提问但未进 awaiting_input」文本启发式（Issue #5453）。"""
    from src.domains.runtime.engine.stall_observe import (
        result_looks_like_question as _impl,
    )

    return bool(_impl(text))


def dispatch_observability_notification(*args, **kwargs):
    """停滞/阻塞通知派发（Issue #5453 patrol 复用同源，不另建通知链）。"""
    from src.domains.runtime.engine.stall_observe import (
        dispatch_observability_notification as _impl,
    )

    return _impl(*args, **kwargs)

def machine_health_capacity_reader(specs: list) -> dict:
    """provider 容量批量读取（判定入口的 ``provider_capacity_reader`` 实现）。

    Issue #6501 F1 整改 + A8-1 归位：engine 模块（``dispatch_decision``）不持
    任何 mgmt 读，容量事实由本函数（runtime 域 public 入口）供给，经
    ``provider_capacity_reader`` 注入判定入口；消费方为 mgmt/event 进程路由与
    runtime 进程 machine-health 路由（加载方进程须配置 ``GRAPE_DSN_MGMT``，
    否则容量维度 fail-open 静默缺省）。

    ``specs``：``[(rid, runtime_type, runtime_info)]``；返回 ``{rid: cap | None}``，
    ``cap = {"active", "max_sandboxes", "provider_uid"}``（仅阻断条目）。

    容量口径与认领链同源：``sandbox_provider_capacity_snapshot``（本模块；mgmt 域
    配置行一次性批量 + 台账活性/在途占位计数）；provider_uid 经
    ``src.domains.mgmt.public.sandbox_provider_uid``（mgmt 进程内为本地读，
    终身稳定键跨进程 payload 统一键）。配置缺行/未启用 → 条目缺省 →
    fail-open（与认领闸同口径，不把「没配置」当「恒满」）。
    """
    out = {int(rid): None for rid, _, _ in (specs or [])}
    try:
        from src.domains.runtime.engine.sandbox_capacity import provider_id_of
    except Exception as _ie:  # noqa: BLE001 - 读入口缺失按无容量处理
        log.warning(f"machine-health: capacity reader import failed: {_ie}")
        return out
    _pid_by_rid: dict[int, str] = {}
    for rid, rtype, rinfo in (specs or []):
        if str(rtype or "").strip().lower() != "cloud":
            continue
        pid = provider_id_of(rinfo)
        if pid:
            _pid_by_rid[int(rid)] = str(pid)
    if not _pid_by_rid:
        return out
    try:
        _pids = sorted(set(_pid_by_rid.values()))
        snap = {str(r.get("provider_id")): r
                for r in sandbox_provider_capacity_snapshot(_pids)}
    except Exception as _e:  # noqa: BLE001 - 快照不可读 fail-open
        log.warning(f"machine-health: provider capacity snapshot failed: {_e}")
        return out
    _uid: dict[str, str] = {}
    try:
        from src.domains.mgmt.public import sandbox_provider_uid
        for pid in _pids:
            if snap.get(pid, {}).get("at_capacity"):
                _uid[pid] = sandbox_provider_uid(pid)
    except Exception as _ue:  # noqa: BLE001 - uid 解析失败不阻断容量判定
        log.warning(f"machine-health: provider uid lookup failed: {_ue}")
    for rid, pid in _pid_by_rid.items():
        row = snap.get(pid)
        if not row or not row.get("at_capacity"):
            continue
        out[rid] = {
            "active": int(row.get("active") or 0),
            "max_sandboxes": int(row.get("max") or 0),
            "provider_uid": str(_uid.get(pid) or ""),
        }
    return out

def local_engine_recognition_disabled() -> bool:
    """本机引擎识别开关（``disable_recognize_local_engine``）的 public 契约。

    Issue #6614 复审（R3）：mgmt 需要该判定但不得直连 ``runtime.engine.engine_select``
    内部模块；实现留在 runtime 侧，调用方只依赖本函数名。
    """
    from src.domains.runtime.engine.engine_select import disable_recognize_local_engine
    return bool(disable_recognize_local_engine())


def wechat_installation_unbound(channel_type, config) -> bool:
    """微信安装行是否仍是未完成扫码的占位符（bot_token 缺失或等于 app_id）。

    连接循环与管理 API 共用同一判定（实现见 wechat.credentials）：
    ``config`` 接受安装表里的原始 JSON 串或已解析的 dict。非微信行恒为 False。
    """
    from src.domains.runtime.im.adapters.wechat.credentials import (
        installation_binding_incomplete as _impl,
    )

    return _impl(channel_type, config)
def admin_bind_probe_sandbox(job_id: str, provider_id: str, template_id: str,
                             engines: list, now_iso: str) -> int:
    """Probe report only enriches template/engine; identity comes from sandbox-status."""
    _eng = ""
    for e in (engines or []):
        _eng = str(e.get("engine") if isinstance(e, dict) else e or "")
        if _eng:
            break
    with _any_cursor(write=True) as c:
        # 新 Probe 台账行没有假 task 身份（task_id=''），身份是 origin_kind/origin_job_id；
        # 历史行仍以 task_id=probe:<job_id> 落库，兼容读取。
        c.execute("UPDATE grape_t_cloud_sandboxes SET origin_kind='probe', origin_job_id=?, "
                  "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                  "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END, observed_at=? "
                  "WHERE ((origin_kind='probe' AND origin_job_id=?) OR task_id=?) "
                  "AND (provider_id=? OR provider_id='')",
                  (str(job_id), str(template_id), _eng, now_iso,
                   str(job_id), f"probe:{job_id}", str(provider_id)))
        return int(c.rowcount or 0)


def admin_mark_sandbox_terminal(sandbox_id: str, state: str, now_iso: str, error: str = "",
                                provider_id: str = "", terminal_reason: str = "") -> int:
    """把被杀掉的探针/残留箱台账推进到终态；provider 必须属于该 job/调用方。

    P1：kill_sandbox job 回报也走这里——结论必须写回台账，否则平台箱已销毁但
    台账仍 running，槽位/UI/巡检全部失真。口径：

    - 只推进仍在动作中的行（creating/running/kill_failed）；已 killed/lost/stale/
      orphaned 的终态行不覆盖（幂等，重复/迟到回报不改既有结论）；
    - ``terminal_reason`` 与 ``tombstone_at`` 按实际列探测写入（旧库无该列则跳过，
      不在 SQL 里硬写）；
    - provider 绑定：只允许本 job/provider 的行（provider_id='' 的历史行兼容）。
    返回命中行数：0 = 已终态/他人/不存在。
    """
    from src.kernel.ddl_safety import table_columns

    _sid = str(sandbox_id or "").strip()
    if not _sid:
        return 0
    with _any_cursor(write=True) as c:
        _cols = {str(x) for x in table_columns(c, "grape_t_cloud_sandboxes")}
        _sets = ["state=?", "last_error=?"]
        _params: list = [str(state), str(error)[:500]]
        if "terminal_reason" in _cols:
            _sets.append("terminal_reason=?")
            _params.append(str(terminal_reason or state)[:32])
        for _col in ("observed_at", "last_refresh_at", "tombstone_at"):
            if _col in _cols:
                _sets.append(f"{_col}=?")
                _params.append(now_iso)
        if "desired_state" in _cols:
            _sets.append("desired_state=?")
            _params.append(str(state))
        if "generation" in _cols:
            _sets.append("generation=COALESCE(generation,0)+1")
        if "updated_at" in _cols:
            _sets.append("updated_at=?")
            _params.append(now_iso)
        _params.extend([_sid, str(provider_id or "")])
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET " + ", ".join(_sets) +
            " WHERE sandbox_id=? AND state IN ('creating','running','kill_failed') "
            "AND (provider_id=? OR provider_id='')", tuple(_params))
        return int(c.rowcount or 0)


def evict_probe_job_context(job_id: str) -> None:
    """让本进程失效某 probe job 的 60s 身份缓存（P2-5 跨域入口）。

    mgmt 把 worker job 置 failed/succeeded 后，同进程 runtime 侧必须立刻不再认
    旧 lease/claim 身份。实现仍在 ``runtime.routes.runtime``，这里只做薄包装，
    避免 mgmt 直连 runtime 内部路由模块（跨域引用收敛到 public）。
    """
    from src.domains.runtime.routes.runtime import _evict_probe_job_context as _impl

    _impl(str(job_id))


def admin_record_probe_sandbox(job_id: str, provider_id: str, sandbox_id: str,
                                template_ref: str, now_iso: str) -> int:
    """P2-6：mgmt Probe 执行后登记台账行：task_id='' + origin probe/job。

    平台探针箱创建时不再伪造 probe-admin-* task；本函数只写 origin 归属。
    """
    _sid = str(sandbox_id or "").strip()
    if not _sid:
        return 0
    from src.kernel.sandbox_uid import new_row_uid
    with _any_cursor(write=True) as c:
        c.execute("SELECT id FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (_sid,))
        row = c.fetchone()
        if row:
            c.execute("UPDATE grape_t_cloud_sandboxes SET origin_kind='probe', "
                      "origin_job_id=?, provider_id=?, template_id=CASE WHEN template_id='' "
                      "THEN ? ELSE template_id END, observed_at=? WHERE sandbox_id=?",
                      (str(job_id), str(provider_id), str(template_ref), now_iso, _sid))
            return int(c.rowcount or 0)
        c.execute(
            "INSERT INTO grape_t_cloud_sandboxes "
            "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
            "last_refresh_at, agent_installed, task_id, created_by, template_id, template_name, "
            "engine_type, last_error, desired_state, observed_at, worker_id, generation, "
            "origin_kind, origin_job_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_row_uid(), "", "", _sid, "", str(provider_id), "killed", now_iso, now_iso,
             0, "", 0, str(template_ref), "", "", "", "killed", now_iso, "", 1,
             "probe", str(job_id)))
        return int(c.rowcount or 0)


_CAPABILITY_PERSIST_LOCK = threading.Lock()
_CAPABILITY_PERSIST_SEEN: dict[int, tuple[tuple[str, ...], str, float]] = {}


def persist_worker_capabilities(credential_id: int, capabilities,
                                worker_version: str = "") -> bool:
    """Record the capabilities a Worker declared on heartbeat/claim.

    The provider_workers table belongs to mgmt: the write goes through the named
    mgmt public primitive. Best-effort (failure only logs) and throttled per
    credential so a 2s claim poll does not become a 2s table write.
    """
    cid = int(credential_id or 0)
    if cid <= 0:
        return False
    from src.kernel.worker_job_contract import (
        normalize_capabilities,
        worker_heartbeat_seconds,
    )

    caps = normalize_capabilities(capabilities)
    key = (tuple(caps["job_types"]), str(worker_version or "").strip()[:64])
    interval = max(15.0, float(worker_heartbeat_seconds()) / 2.0)
    now = time.monotonic()
    with _CAPABILITY_PERSIST_LOCK:
        prev = _CAPABILITY_PERSIST_SEEN.get(cid)
        if prev and prev[0] == key and (now - prev[1]) < interval:
            return False
        _CAPABILITY_PERSIST_SEEN[cid] = (key, now)
    try:
        from src.domains.mgmt.public import update_sandbox_worker_capabilities
        update_sandbox_worker_capabilities(
            cid, worker_version=key[1], job_types=list(key[0]))
        return True
    except Exception as exc:  # noqa: BLE001 - 能力落库永不阻断 heartbeat/claim
        log.warning(f"worker capability persist failed credential={cid}: {exc}")
        return False


def admin_purge_probe_jobs(retention_days: int = 90, dry_run: bool = True) -> dict:
    """P2-7：清理过期 probe job 台账（仅 succeeded/failed/cancelled）。

    probe job 表归 mgmt（控制面台账），SQL 已下沉
    ``mgmt.public.purge_terminal_sandbox_worker_jobs``；本入口只转发，调用方与
    返回结构不变（活跃 queued/running 永不删除，默认 dry-run）。
    """
    from src.domains.mgmt.public import purge_terminal_sandbox_worker_jobs
    return purge_terminal_sandbox_worker_jobs(retention_days, dry_run)


def admin_purge_terminal_sandboxes(retention_days: int = 30) -> int:
    """按保留期删除终态台账行，防止 grape_t_cloud_sandboxes 无界增长。"""
    from datetime import datetime, timedelta, timezone
    _cut = (datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))).isoformat()
    with _any_cursor(write=True) as c:
        c.execute("DELETE FROM grape_t_cloud_sandboxes WHERE state IN "
                  "('killed','lost','stale','orphaned','setup_failed') AND "
                  "COALESCE(NULLIF(observed_at,''), NULLIF(last_refresh_at,''), created_at) < ?",
                  (_cut,))
        return int(c.rowcount or 0)


def admin_offline_provider_runtimes(provider_id: str, template_id: str, now_iso: str) -> int:
    """模板禁用时下线对应 cloud runtime（runtime 域写，mgmt 不得直写 agent_runtimes）。"""
    with _any_cursor(write=True) as c:
        c.execute("UPDATE agent_runtimes SET status='offline', updated_at=? "
                  "WHERE runtime_type='cloud' AND provider_id=? AND template_id=?",
                  (now_iso, str(provider_id), str(template_id)))
        return int(c.rowcount or 0)


def admin_runtime_credential_row(cid: int) -> dict | None:
    """管理台读取 runtime 凭据（不含 token_hash），任意拓扑走 runtime owner 连接。

    兼容未迁移旧库：cred_type/platform 是后加列，缺列时退回基础列并置空
    （空 = 不参与平台能力声明，不阻断 worker 升级/管理列表）。
    """
    with _any_cursor() as c:
        try:
            c.execute("SELECT id, name, scope, status, device_name, cred_type, platform "
                      "FROM runtime_credentials WHERE id=?", (int(cid),))
            row = c.fetchone()
        except Exception:
            c.execute("SELECT id, name, scope, status, device_name "
                      "FROM runtime_credentials WHERE id=?", (int(cid),))
            row = c.fetchone()
            if row:
                row = tuple(row) + ("", "")
    if not row:
        return None
    return {"id": int(row[0]), "name": row[1] or "", "scope": row[2] or "",
            "status": row[3] or "", "device_name": row[4] or "",
            # 沙箱 Worker 的平台声明（mapping/能力判定用；空 = legacy 普通 Worker）。
            "cred_type": (row[5] if len(row) > 5 else "") or "",
            "platform": (row[6] if len(row) > 6 else "") or ""}


def admin_reissue_runtime_credential(cid: int, token_hash: str, reset_device: bool = False) -> int:
    """管理台轮换 token（可选重置 device）；返回受影响行数。"""
    with _any_cursor(write=True) as c:
        if reset_device:
            c.execute("UPDATE runtime_credentials SET token_hash=?, device_name='' WHERE id=?",
                      (token_hash, int(cid)))
        else:
            c.execute("UPDATE runtime_credentials SET token_hash=? WHERE id=?",
                      (token_hash, int(cid)))
        return int(c.rowcount or 0)


def admin_update_runtime_credential_name(cid: int, name: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET name=? WHERE id=?", (name, int(cid)))
        return int(c.rowcount or 0)


def admin_set_runtime_credential_status(cid: int, status: str) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET status=? WHERE id=?", (status, int(cid)))
        return int(c.rowcount or 0)


def admin_reset_runtime_credential_device(cid: int) -> int:
    with _any_cursor(write=True) as c:
        c.execute("UPDATE runtime_credentials SET device_name='' WHERE id=?", (int(cid),))
        return int(c.rowcount or 0)


def log_task_llm_blocked_audit(task_id: str = "", user_id: str = "",
                               runtime_id: int = 0, engine_type: str = "",
                               mode: str = "", reason: str = "", source: str = "",
                               required_config: str = "") -> bool:
    """「任务因缺 LLM 凭据留队列」的审计留痕（mgmt 审计表，跨域走 public）。

    认领资格闸不消费任务、只让任务排队等待配置；这条审计是平台侧决策的留痕
    （task/user/engine/mode/source/reason），与结构化日志互补。写失败只告警。
    """
    from src.domains.mgmt.public import log_audit

    try:
        log_audit(
            "task_llm_blocked", user_id=str(user_id or ""), operator_id="0",
            detail={"task_id": str(task_id or ""),
                    "runtime_id": int(runtime_id or 0),
                    "engine_type": str(engine_type or ""),
                    "mode": str(mode or ""),
                    "reason": str(reason or ""),
                    "source": str(source or ""),
                    "required_config": str(required_config or ""),
                    "action": "queue_wait"})
        return True
    except Exception as exc:  # noqa: BLE001 - 审计失败不阻断认领链
        log.warning(f"llm gate audit write failed task={task_id}: {exc}")
        return False


# ── 纯配置校验/归一化（mgmt → runtime public facade；零平台 IO）──────────────
# 控制面不允许直接 get_adapter 做任何平台调用；但「按 ui_schema 校验字段」和
# 「DB 行归一化成 adapter 配置」是声明层纯函数，不触网络。集中在这里，
# mgmt 只依赖 public 符号（文档 §10.23 的静态判据）。
def validate_sandbox_provider_extra_config(platform: str, extra) -> dict:
    """按平台 adapter 的 ui_schema 校验 extra_config（纯声明校验）。"""
    adapter = get_adapter(platform)
    if adapter is None:
        return dict(extra or {})
    return adapter.validate_extra_config(extra or {})


def normalize_sandbox_provider_config(platform: str, row: dict):
    """DB 行 → adapter 归一化配置（纯映射）；无 adapter 返回 None。"""
    adapter = get_adapter(platform)
    if not adapter:
        return None
    return adapter.normalize_db_config(dict(row or {}))


def sandbox_platform_supports(platform: str, capability: str) -> bool:
    """平台是否实现某能力（只读 hasattr，不触网络）。"""
    adapter = get_adapter(platform)
    return bool(adapter is not None and getattr(adapter, capability, None) is not None)
