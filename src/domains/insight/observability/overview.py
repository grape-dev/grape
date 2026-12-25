"""可观测性 · 总览聚合（`/api/obs/overview` 的服务层）。

设计：docs/weekly-07/observability-overview-page-design.md
边界：docs/weekly-07/observability-redesign-design.md §5.3 —— 只返回**调用者可见范围**内的数据，
越权仓库直接 404；不下发任何平台基础设施（DB/连接池/主机拓扑）信息。

两个实现要点（踩过的坑，改动前先读）：

1. **分桶在 Python 做，不用 SQL 日期函数。** 库里时间有裸 CST 串、也有 UTC ISO 两种形态
   （见 src/api/time_utils.normalize_event_time），SQLite 与 MySQL 的日期函数又不通用，
   统一 normalize 后在 Python 分桶，才能跨方言得到一致结果。
2. **可见范围复用既有口径**，不另立一套：
   - 仓库：`user_repos` 缓存 + 组织过滤（与 `/repos/member`、`routes/repos._filter_repos` 同源）
   - 设备：`runtime_credentials` 的 scope/owner/repo 规则（与 `dashboard.ops_overview` 同源）
"""

from __future__ import annotations

import statistics

from datetime import datetime, timedelta, timezone

from typing import Any, Dict, List, Optional, Tuple

from src.kernel.time_utils import normalize_event_time
from src.domains.insight.observability.llm_usage import effective_model

# range → (窗口秒数, 分桶秒数)。桶数上限约 60，避免柱条细如发丝（见总览设计 §5「点数上限」）
RANGE_SPECS: Dict[str, Tuple[int, int]] = {
    "1h":  (3600,        60),
    "6h":  (6 * 3600,    300),
    "24h": (24 * 3600,   1800),
    "7d":  (7 * 86400,   10800),
}

DEFAULT_RANGE = "24h"

class RepoNotVisible(Exception):
    """请求的仓库不在调用者可见范围内 —— 路由层转 404（不是 403，避免探测存在性）。"""

def _repo_dim(repo_key: str) -> str:
    return f"repo:{repo_key}"

def _dt(raw: Any) -> Optional[datetime]:
    """任意存储形态 → 带时区的 UTC datetime；解析不了返回 None（不抛）。"""
    s = normalize_event_time(raw)
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

def _bucket_start(ts: datetime, start: datetime, bucket: int) -> datetime:
    delta = int((ts - start).total_seconds())
    return start + timedelta(seconds=(delta // bucket) * bucket)

def _p95(values: List[float]) -> Optional[float]:
    if not values:
        return None
    vs = sorted(values)
    idx = max(0, min(len(vs) - 1, int(round(0.95 * (len(vs) - 1)))))
    return round(vs[idx], 1)

def _raise_lock_timeout(exc: BaseException) -> None:
    from src.kernel.db_lock_metrics import LockAcquireTimeout
    if isinstance(exc, LockAcquireTimeout):
        raise exc


def is_personal_scope(org_id: str) -> bool:
    """组织上下文是否按「个人空间」口径 —— 本页仓库/设备两条可见性共用这一个判据。

    三种输入都算个人口径：空串、`'0'`（会话没落在任何真实组织行上）、`organization.is_personal=1`。
    其余（真实团队组织）按团队隔离。判定本身抛错时**收紧为团队**（fail-closed），
    绝不因为一次读失败把别组织的仓库/设备放进来。
    """
    _org = str(org_id or "")
    if not _org or _org == "0":
        return True
    try:
        from src.domains.mgmt.public import is_org_personal
        return bool(is_org_personal(_org))
    except Exception as e:  # noqa: BLE001
        _raise_lock_timeout(e)
        log.warning(f"obs is_personal_scope({_org!r}) failed, fall back to team scope: {e}")
        return False


def visible_repo_keys(user: Dict[str, Any]) -> List[str]:
    """调用者可见的仓库 key 列表（gitcode:/github: 前缀）。只读缓存，不触发 VCS 同步。

    与 `/repos/member` 同源：user_repos 缓存 + 组织隔离（非个人组织只显示本组织已托管的）。
    缓存为空 → 返回空列表（不降级为"全部可见"，否则等于没有边界）。
    """
    uid = str(user.get("id") or "")
    if not uid:
        return []
    try:
        from src.domains.mgmt.public import get_user_repos
        from src.domains.mgmt.public import _filter_repos     # 口径同源，勿另写一套
        from src.domains.mgmt.public import org_managed_repos
        from src.domains.mgmt.public import list_owned_managed_repos
    except Exception:
        return []
    org_id = str(user.get("org_id") or "")
    # 个人/团队口径集中一处（仓库维度与设备维度共用，防止两条可见性分叉）
    _is_personal = is_personal_scope(org_id)
    _filt_org = 0 if _is_personal else org_id
    keys: set[str] = set()
    _managed_fallback = True
    try:
        cached = get_user_repos(uid) or []
    except Exception as e:
        _raise_lock_timeout(e)
        log.warning(f"obs visible_repo_keys cache read failed user={uid}: {e}")
        cached = []
    if cached:
        if _is_personal:
            keys |= {str((r or {}).get("repo_key") or "") for r in cached}
        else:
            try:
                rows = _filter_repos(uid, cached, org_id=_filt_org)
                keys |= {str((r or {}).get("repo_key") or "") for r in rows}
                _managed_fallback = False
            except Exception as e:
                _raise_lock_timeout(e)
                log.warning(f"obs visible_repo_keys org filter failed user={uid}: {e}")
    # user_repos 是同步缓存：本人名下已托管但没进缓存的仓库，用托管关系兜底，
    # 否则这些仓库上的告警/可观测数据对本人永远不可见（repo 视图直接 404）。
    if _managed_fallback:
        try:
            _scope_org = "" if _is_personal else org_id
            keys |= {str((r or {}).get("repo_key") or "") for r in org_managed_repos(uid, _scope_org)}
        except Exception as e:
            _raise_lock_timeout(e)
            log.warning(f"obs visible_repo_keys org managed fallback failed user={uid}: {e}")
    if _is_personal:
        try:
            _names = [user.get("username") or "", user.get("gitcode_id") or ""]
            keys |= set(list_owned_managed_repos([n for n in _names if n]))
        except Exception as e:
            _raise_lock_timeout(e)
            log.warning(f"obs visible_repo_keys owned fallback failed user={uid}: {e}")
    return sorted({k for k in keys if k})

def _scope_keys(user: Dict[str, Any], repo: str) -> List[str]:
    """解析本次查询的仓库范围；越权抛 RepoNotVisible。"""
    visible = visible_repo_keys(user)
    if not repo:
        return visible
    from src.kernel.repo_key import to_repo_key
    want = set(repo_key_candidates(to_repo_key(repo)))  # S94/D69：候选集统一（S25 helper）
    hit = sorted(want & set(visible))
    if not hit:
        raise RepoNotVisible(repo)
    return hit

def _cred_visibility(user: Dict[str, Any], repo_keys: List[str]) -> Tuple[str, List[Any]]:
    """设备/引擎可见性 WHERE 片段 —— 与 dashboard.ops_overview 的 runtime_credentials 口径一致：
    非个人组织按 org_id 隔离；指定仓库时 global + 自己的 user + 该仓的 worker；否则 global + 自己的。
    """
    _uname = user.get("username") or ""
    org_id = str(user.get("org_id") or "")
    _is_personal = is_personal_scope(org_id)
    if org_id and not _is_personal:
        return " AND org_id=?", [org_id]
    if repo_keys:
        ph = ",".join("?" * len(repo_keys))
        return f" AND (scope='global' OR (scope='user' AND owner_name=?) OR repo_key IN ({ph}))", \
               [_uname, *repo_keys]
    return " AND (scope='global' OR (scope='user' AND owner_name=?))", [_uname]

_TASK_COLUMNS = ("id", "status", "repo_key", "agent_type", "created_at", "started_at", "completed_at")


def _fetch_tasks(repo_keys: List[str], since: str = "") -> Tuple[List[Dict[str, Any]], bool]:
    """范围内任务（窗口 SQL 粗筛在 runtime 原语完成，精确窗口在 Python 侧）。

    第二个返回值 = 本次是否取到数据。失败不能只吞成空列表：空列表同时是「窗口内
    真没有任务」，上层据此把任务段标 degraded 并把计数下发 null。

    `agent_tasks` 归 runtime：走 runtime public 基集原语（自有 DSN 打 runtime、单库回落
    进程库）。原实现用 insight 进程主库游标直查，三库独立后该库没有这张表（视图 0）→
    1146 被本函数的 `except` 吞成空列表：任务图、成功率、p95 耗时整块静默为空。
    列名映射是展示口径，留本域；`_TASK_COLUMNS` 与 owner 原语的列序逐字一致。
    """
    if not repo_keys:
        return [], True
    from src.domains.runtime.public import obs_overview_task_rows_any
    try:
        rows = obs_overview_task_rows_any(repo_keys, since=since)
    except Exception as e:
        log.warning(f"obs overview: task rows failed: {e}")
        return [], False
    return [dict(zip(_TASK_COLUMNS, r)) for r in rows], True

def _fetch_usage(repo_keys: List[str], since: str = "") -> Tuple[List[Dict[str, Any]], bool]:
    """范围内、**窗口内**的 LLM 用量台账行（table: obs_llm_usage）。

    第二个返回值同 `_fetch_tasks`：读表失败必须与「窗口内没有用量」分开。

    `since` 必须是「存储层时间口径」的字符串（`time_utils.db_now_str` 生成）：
    `obs_llm_usage.created_at` 走 DDL 默认值，MySQL 下是 CST 本地墙钟、SQLite 下是 UTC，
    用 UTC ISO 串比较会错位 8 小时（同 metric_rollup.fetch_usage_rows 的口径）。

    为什么要在 SQL 里筛：本表按天增长（dev 实测 20.5 万行），原先只按 repo 捞全表再在
    Python 侧过滤时间窗，Token 卡片既永远显示「建库以来累计」（累加写在窗口判断之外），
    刷新一次又把整表拉进内存 —— 页面越用越慢。
    """
    if not repo_keys:
        return [], True
    out: List[Dict[str, Any]] = []
    try:
        # 取库句柄也在 try 内：句柄拿不到是「这一段没读到」，不该让整份总览 500。
        from src.kernel.owner_db import db_pair
        db, db_lock = db_pair("insight")
        ph = ",".join("?" * len(repo_keys))
        args: List[Any] = list(repo_keys)
        sql = (
            "SELECT substr(created_at, 1, 19) AS bk,"
            " CASE WHEN substr(created_at, 11, 1) = 'T' THEN substr(created_at, 20) ELSE '' END AS tz,"
            " model_key, model_raw, source,"
            " COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0),"
            " COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0),"
            " COALESCE(SUM(reasoning_tokens), 0)"
            f" FROM obs_llm_usage WHERE repo_key IN ({ph})"
        )
        if since:
            sql += " AND created_at >= ?"
            args.append(since)
        sql += " GROUP BY bk, tz, model_key, model_raw, source"
        with db_lock:
            c = db.cursor()
            c.execute(sql, tuple(args))
            rows = c.fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning(f"obs overview: usage rows failed: {e}")
        return [], False
    for bk, tz, model_key, model_raw, source, i_in, i_out, i_cr, i_cw, i_rz in rows:
        out.append({
            "created_at": f"{bk}{tz or ''}",
            "model_key": model_key, "model_raw": model_raw, "source": source,
            "input_tokens": i_in, "output_tokens": i_out,
            "cache_read_tokens": i_cr, "cache_write_tokens": i_cw,
            "reasoning_tokens": i_rz,
        })
    return out, True


def _fetch_engines(user: Dict[str, Any], repo_keys: List[str]) -> Tuple[int, int, bool]:
    """(在线设备数, 总数, 是否取到) —— 按可见性口径过滤 runtime_credentials。

    `runtime_credentials` 归 runtime：可见性三口径（非个人组织按 org_id / 指定仓库
    global+本人+该仓 / 其余 global+本人）在归属域解析（`_cred_visibility_where` 同源，
    与 dashboard.ops_overview 一套语义），本域只保留在线判定。原实现把 WHERE 片段拼进
    SQL 直查 insight 进程库 → 三库下 1146 → 本函数 except 吞成 (0, 0)：设备 KPI 恒 0/0。
    """
    org_id = str(user.get("org_id") or "")
    # 与 visible_repo_keys / _cred_visibility 同一判据（防止 KPI 与列表口径分叉）
    _is_personal = is_personal_scope(org_id)
    from src.domains.runtime.public import obs_overview_credential_status_rows_any
    try:
        from src.domains.runtime.public import derive_runtime_health
    except Exception:
        derive_runtime_health = None
    try:
        rows = obs_overview_credential_status_rows_any(
            org_id=org_id, personal_org=_is_personal,
            uname=user.get("username") or "", repo_keys=repo_keys)
    except Exception as e:
        log.warning(f"obs overview: credential rows failed: {e}")
        return 0, 0, False
    now = datetime.now(timezone.utc)
    _now_ts = now.timestamp()
    total = online = 0
    for status, last_seen in rows:
        total += 1
        if derive_runtime_health is not None:
            try:
                if derive_runtime_health(status or "offline", last_seen, _now_ts) == "online":
                    online += 1
            except Exception:
                pass
        elif (status or "") == "online":
            online += 1
    return online, total, True


# stale 归因只看最近一段：rollup 是否新鲜取决于近期事件写，与展示 range 长度无关。
_STALE_ATTRIBUTION_WINDOW_SECONDS = 600.0


def _stale_reason() -> str:
    """Issue #6742：rollup 回退 live 时的滞后归因。

    近期（600s）有非幂等写读超时未落定 → ``event_write_failure``，否则归 rollup
    作业自身（``rollup_lag``）。写歧义按窗口读取，滑出窗口即恢复，不会在历史任意
    一次歧义后永久停在 event_write_failure。读数失败一律回退 rollup_lag，不虚构归因。
    """
    try:
        from src.kernel.gsb import metrics as _gsb_metrics
        snapshot = _gsb_metrics.write_ambiguous_snapshot(
            window_seconds=_STALE_ATTRIBUTION_WINDOW_SECONDS)
        if int(snapshot.get("total") or 0) > 0:
            return "event_write_failure"
    except Exception as e:  # noqa: BLE001 - 归因失败不影响总览返回
        log.debug(f"obs overview: stale reason probe failed: {e}")
    return "rollup_lag"


def build_overview(user: Dict[str, Any], repo: str = "", range_str: str = DEFAULT_RANGE) -> Dict[str, Any]:
    """总览聚合。越权仓库抛 RepoNotVisible（路由层转 404）。"""
    if range_str not in RANGE_SPECS:
        range_str = DEFAULT_RANGE
    span, bucket = RANGE_SPECS[range_str]
    now = datetime.now(timezone.utc)
    start = now - timedelta(seconds=span)

    repo_keys = _scope_keys(user, repo)
    from src.kernel.time_utils import db_now_str
    since = db_now_str(-(span + 86400))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_tasks = pool.submit(_fetch_tasks, repo_keys, since)
        f_usage = pool.submit(_fetch_usage, repo_keys, since)
        f_engines = pool.submit(_fetch_engines, user, repo_keys)
        tasks, tasks_ok = f_tasks.result()
        usage, usage_ok = f_usage.result()
        engines_online, engines_total, engines_ok = f_engines.result()

    # 读不到的段点名进 degraded，其聚合值下发 null —— 空数组/全 0 桶与「真 0」在前端
    # 不可区分，前者会被画成「平台没有任务/没有设备」。
    degraded: List[str] = []
    if not tasks_ok:
        degraded.append("tasks")
    if not usage_ok:
        degraded.append("tokens")
    if not engines_ok:
        degraded.append("engines")

    # ---- 任务：窗口内 + 分桶 ----
    nbuckets = max(1, span // bucket)
    buckets = [start + timedelta(seconds=i * bucket) for i in range(nbuckets)]
    bx = {b.isoformat(): i for i, b in enumerate(buckets)}
    completed = [0] * nbuckets
    failed = [0] * nbuckets
    cancelled = [0] * nbuckets

    queue_depth = 0
    finished_in_window: List[Dict[str, Any]] = []
    durations: List[float] = []
    for t in tasks:
        st = (t.get("status") or "").lower()
        if st in ("queued", "dispatched"):
            queue_depth += 1
        cdt = _dt(t.get("created_at"))
        if cdt and start <= cdt <= now:
            i = bx.get(_bucket_start(cdt, start, bucket).isoformat())
            if i is not None:
                if st == "completed":
                    completed[i] += 1
                elif st == "failed":
                    failed[i] += 1
                elif st == "cancelled":
                    cancelled[i] += 1
        # 完成情况看 completed_at（决定成功率与耗时）
        fdt = _dt(t.get("completed_at"))
        if fdt and start <= fdt <= now:
            finished_in_window.append(t)
            sdt = _dt(t.get("started_at"))
            if sdt:
                durations.append((fdt - sdt).total_seconds())

    done = sum(1 for t in finished_in_window if (t.get("status") or "").lower() == "completed")
    bad = sum(1 for t in finished_in_window
              if (t.get("status") or "").lower() in ("failed", "cancelled"))
    success_rate = round(done * 100.0 / (done + bad), 1) if (done + bad) else None

    rate = []
    for i in range(nbuckets):
        tot = completed[i] + failed[i] + cancelled[i]
        rate.append(round(completed[i] * 100.0 / tot, 1) if tot else None)

    # ---- Token：窗口内 + 分桶 ----
    t_in = [0] * nbuckets
    t_out = [0] * nbuckets
    t_cache = [0] * nbuckets
    model_agg: Dict[str, int] = {}
    tokens_total = 0
    for u in usage:
        cdt = _dt(u.get("created_at"))
        _i = None
        if cdt and start <= cdt <= now:
            _i = bx.get(_bucket_start(cdt, start, bucket).isoformat())
        i_in = int(u.get("input_tokens") or 0)
        i_out = int(u.get("output_tokens") or 0)
        i_c = int(u.get("cache_read_tokens") or 0) + int(u.get("cache_write_tokens") or 0)
        i_r = int(u.get("reasoning_tokens") or 0)
        if _i is None:
            # 窗口外的行不计入任何口径（Token 卡片 / 模型占比 / 趋势同源），
            # 否则 1h/6h/24h 切换对卡片纹丝不动（2026-12-03 实测：全量 2310 亿 vs 24h 79 亿）。
            continue
        tot = i_in + i_out + i_c + i_r
        tokens_total += tot
        mk = effective_model(u.get("model_key"), u.get("model_raw"))
        # 无有效模型的 token 折算到哨兵行（Issue #6456）——占比可见即可观测缺模型名的量级。
        model_agg[mk] = model_agg.get(mk, 0) + tot
        t_in[_i] += i_in
        t_out[_i] += i_out + i_r          # reasoning 并入 output（多数厂商按 output 计价）
        t_cache[_i] += i_c

    model_share = []
    for mk, tot in sorted(model_agg.items(), key=lambda kv: -kv[1])[:8]:
        model_share.append({
            "model": mk, "tokens": tot,
            "share": round(tot * 100.0 / tokens_total, 1) if tokens_total else 0,
        })

    charts = {
        "task_outcome": {
            "buckets": [b.isoformat() for b in buckets],
            "completed": completed, "failed": failed, "cancelled": cancelled, "rate": rate,
        },
        "token_trend": {
            "buckets": [b.isoformat() for b in buckets],
            "input": t_in, "output": t_out, "cache": t_cache,
        },
        "model_share": model_share,
        "source": "live",           # live=直查原始表；rollup=读聚合表（P1-2）
    }
    # P1-2：趋势优先读 rollup（跨机可见、重启不丢、表大了也不慢）；无数据则回退直查
    _rollup_used = False
    _rollup_considered = len(repo_keys) <= 200
    try:
        from src.domains.insight.observability import metric_rollup
        dims = [_repo_dim(k) for k in repo_keys] if _rollup_considered else []
        rolled = metric_rollup.overview_trends(dims, start, bucket, nbuckets) if dims else None
        if rolled:
            charts["task_outcome"] = rolled["task_outcome"]
            charts["token_trend"] = rolled["token_trend"]
            charts["source"] = "rollup"
            _rollup_used = True
    except Exception as e:
        log.warning(f"obs overview: rollup trends failed, fallback to live: {e}")

    # Issue #6742：回退 live 时显式标注滞后原因，避免把「事件写失败导致 rollup 停摆」
    # 误判成 rollup 作业自身问题。写歧义计数是事件写未落定的直接证据。
    # 仅「本可读 rollup 却回退」才算 stale；仓库过多主动跳过 rollup、或可见仓库为空
    # 都属正常 live 口径（空结果不是 lag）。
    if _rollup_considered and repo_keys and not _rollup_used:
        charts["stale_reason"] = _stale_reason()

    # 降级段整段下发 null。趋势已由 rollup 供给时（另一条数据源）不算降级，
    # 但 model_share 只来自直查，直查失败就没有可信来源。
    if not tasks_ok and not _rollup_used:
        charts["task_outcome"] = None
    if not usage_ok:
        charts["model_share"] = None
        if not _rollup_used:
            charts["token_trend"] = None

    return {
        "range": range_str,
        "bucket_seconds": bucket,
        "generated_at": now.isoformat(),
        "scope": {
            "repo": repo or "",
            "repos": len(repo_keys),
            "restricted": True,
        },
        "kpis": {
            "queue_depth": queue_depth if tasks_ok else None,
            "success_rate": success_rate if tasks_ok else None,
            "p95_duration_s": _p95(durations) if tasks_ok else None,
            "engines_online": engines_online if engines_ok else None,
            "engines_total": engines_total if engines_ok else None,
            "tokens": tokens_total if usage_ok else None,
        },
        "degraded": degraded,
        "charts": charts,
    }

from src.kernel.config import log

from src.kernel.repo_key import repo_key_candidates  # S94/D69：候选集统一
