"""Runtime API 路由。

M2：任务状态轮询 / 取消（用户 token）。
M3：/api/runtime/* 协议端点（register/heartbeat/claim/report），仅 rta_ 凭据可过（D2 凭据隔离）。
见 agent-runtime-event-full-design.md §6 / tech-impl.md §3。
"""

import asyncio, collections, contextlib, hashlib, json, os, threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import NoReturn
from fastapi import APIRouter, HTTPException, Depends, Request, Query
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, field_validator, model_validator
from src.api.deps import (require_no_session_token, require_no_session_token_or_admin,
                           require_org_member, require_runtime_owner_or_admin,
                           get_current_user_or_api_key)
from src.api.auth_caps import is_worker_or_api_key
from src.domains.runtime.engine.health import apply_runtime_state
from src.kernel.config import log
from src.kernel.domain_db import cursor as _domain_cursor
from src.domains.runtime.engine import stale_uid as _stale_uid

from src.domains.runtime.routes.runtime_id_validation import RuntimeIdGuardRoute

from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate

from src.api.time_utils import normalize_event_time
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as AGENT_TAGS, _PRIO_GLOBAL
from src.domains.runtime.engine.role_caps import _DEFAULT_MAX_CONCURRENT
from src.domains.runtime.task_access import (
    ensure_task_access, ensure_task_user_access,
)
from src.domains.runtime.engine.health import apply_runtime_state, parse_dt

_PROBE_SPAWN_FAIL_TRIP = max(1, int(os.environ.get("RUNTIME_PROBE_SPAWN_FAIL_TRIP", "50")))

try:
    _FALLBACK_TASK_SCAN_LIMIT = max(1, int(os.environ.get("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT", "500")))
except (TypeError, ValueError):
    _FALLBACK_TASK_SCAN_LIMIT = 500
    log.warning("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT bad value %r, fallback to 500",
                os.environ.get("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT"))

from src.kernel import db_registry as _dbreg


@contextlib.contextmanager
def _runtime_cursor():
    """runtime 域独立连接（三库拓扑）；单库/测试拓扑回落进程主库 + db_lock。

    agent 的高频端点（心跳、标签、认领）不能挂在进程级 db_lock 上：sweeper 持锁做
    整表扫描时，这些请求全部排队到客户端 sock_read 超时，表现为「引擎经常失联」
    （心跳连续失败三次即 offline），而不是“服务变慢”。实测 2026-11-15：
    远端两个凭据下的四个引擎心跳长期停在 137s（实测）。
    """
    if _dbreg.uses_own_dsn("runtime"):
        conn = _dbreg.new_connection("runtime", autocommit=True)
        try:
            yield conn.cursor()
        finally:
            try:
                conn.close()
            except Exception as _ce:
                log.debug(f"runtime 独立连接关闭失败: {_ce}")
        return
    with db_lock:
        yield db.cursor()

def _register_healthy_guard(c, rid: int, reported: bool) -> int:
    """Issue #700：register 降级守卫——已 healthy 且探活新鲜的行不被瞬时探测打回 0。

    震荡根因：worker re-register（每 300s）用 ACP 握手探测（15s 总闸）判
    healthy，Windows 冷启动易超时 → 上报 False；而心跳探活（每 600s）真跑
    ACP 成功后把 healthy 升回 1。两写入源打架导致 healthy 大部分时间为 0。

    守卫规则（仅作用于 UPDATE 分支的 1→0 方向）：
    - DB 行 healthy=1 且 probe_status='ok' 且 probe_last 距今 ≤ 新鲜窗口
      （默认 2×RUNTIME_PROBE_INTERVAL=1200s，env RUNTIME_PROBE_INTERVAL 可调）
      → 保持 1（探活方为更权威的端到端判定，瞬时握手超时不降级）；
    - 探活过期 / probe_status 非 ok / 已不健康 / 上报 True → 不干预
      （真实故障仍由心跳连败路径（probe_fail_count≥2 → 0）正常摘除；
      spawn_failed 另有独立计数 probe_spawn_fail_count 兜底，见 runtime_heartbeat）。

    INSERT 分支（新引擎首注册）不经此函数——上报值原样生效。
    """
    try:
        row = c.execute(
            "SELECT healthy, probe_status, probe_last FROM agent_runtimes WHERE id=?",
            (rid,)).fetchone()
        if not row:
            return 1 if reported else 0
        cur_healthy, probe_status, probe_last = (row[0] or 0), (row[1] or ""), (row[2] or "")
        if reported or not cur_healthy:
            return 1 if reported else 0
        if (probe_status or "").strip().lower() != "ok":
            return 0
        _window = _resolve_probe_fresh_window()
        try:
            _last = datetime.fromisoformat(probe_last)
            if _last.tzinfo is None:
                _last = _last.replace(tzinfo=timezone.utc)
            fresh = (datetime.now(timezone.utc) - _last).total_seconds() <= _window
        except Exception:
            fresh = False
        if fresh:
            log.info(f"register healthy-guard: runtime={rid} probe ok within {_window}s, "
                     f"keep healthy=1 (transient ACP check downgrade suppressed)")
            return 1
        return 0
    except Exception as _ge:
        log.warning(f"register healthy-guard failed (runtime={rid}): {_ge}")
        return 1 if reported else 0




def seed_role_caps_from_declared(c, rid: int, declared=None, user_set=None) -> list:
    """Issue #3396 A8b：按声明的 role_tags 播种角色能力行（声明即收窄）。

    特殊场景机器（如 only-sre）用 role_tags 声明受限角色，口径切到
    engine_capabilities 后不能因为「能力行为空」被补成 'all' 而失去收窄。

    - declared=None → 读 agent_runtimes.role_tags（存量行迁移面）；
    - 仅在「尚无角色行」或「只有自动补的 all」时改写（接口/UI 写入的非 all 行不动）；
    - tags_user_set=1（用户手工配置过）一律不动；
    - 声明里无合法角色值 → 返回 []（由调用方决定是否回落 'all'）。

    返回实际播种的标签列表（未改写返回 []）。
    """
    try:
        if declared is None or user_set is None:
            row = c.execute(
                "SELECT ifnull(role_tags,''), ifnull(tags_user_set,0) FROM agent_runtimes WHERE id=?",
                (rid,)).fetchone()
            if not row:
                return []
            if declared is None:
                try:
                    _p = json.loads(row[0] or "[]")
                    declared = _p if isinstance(_p, list) else []
                except Exception:
                    declared = []
            if user_set is None:
                user_set = row[1] or 0
        if user_set:
            return []
        tags = [str(t).strip().lower() for t in (declared or []) if str(t).strip()]
        tags = [t for t in dict.fromkeys(tags) if t in AGENT_TAGS]
        if not tags:
            return []
        rows = c.execute(
            "SELECT tag, enabled FROM engine_capabilities WHERE runtime_id=?", (rid,)).fetchall()
        cur_roles = []
        for _t, _e in rows:
            _t = str(_t or "").strip().lower()
            if _t == "all" or _t in AGENT_TAGS:
                cur_roles.append((_t, int(_e or 0)))
        if not cur_roles:
            pass
        elif cur_roles != [("all", 1)]:
            return []
        else:
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag='all'", (rid,))
        _now = datetime.now(timezone.utc).isoformat()
        _rows_sql = " UNION ALL ".join(
            "SELECT ? AS runtime_id, ? AS tag, %d AS max_concurrent, %d AS priority,"
            " 1 AS enabled, ? AS created_at, ? AS updated_at"
            % (_DEFAULT_MAX_CONCURRENT, _PRIO_GLOBAL) for _t in tags)
        c.execute(
            "INSERT INTO engine_capabilities "
            "(runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
            "SELECT runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at"
            " FROM (" + _rows_sql + ") AS _seed_rows WHERE NOT EXISTS ("
            "  SELECT 1 FROM engine_capabilities WHERE runtime_id=? AND tag IN ("
            + ",".join("?" * (len(AGENT_TAGS) + 1)) + "))",
            tuple(v for _t in tags for v in (rid, _t, _now, _now))
            + (rid, "all", *sorted(AGENT_TAGS)))
        log.info(f"role caps seeded: rid={rid} tags={tags} (declared role_tags)")
        return tags
    except Exception as _se:
        log.warning(f"role caps seed failed (runtime={rid}): {_se}")
        return []


router = APIRouter(prefix="/api/runtime", tags=["runtime"],
                   route_class=RuntimeIdGuardRoute)

_PKG_DOWNLOAD_LIMIT = int(os.environ.get("PKG_DOWNLOAD_MAX_CONCURRENT", "5"))
_pkg_download_count = 0
_pkg_download_lock = threading.Lock()



_CRED_REJECT_STATE: dict = {}
_CRED_REJECT_LOCK = threading.Lock()
_CRED_REJECT_LAST_PRUNE = 0.0
_CRED_REJECT_METRICS = None
_CRED_REJECT_METRICS_LOCK = threading.Lock()
_CRED_REJECT_METRIC_SERIES: dict = {}
_CRED_REJECT_METRIC_LAST_PRUNE = 0.0
_CRED_REJECT_METRIC_LOCK = threading.Lock()


def _cred_reject_threshold() -> int:
    """聚合告警阈值：窗口内拒绝次数达到即告警（env 可调；非法值回落默认）。

    初值 5：现场风暴速率 48/h ≈ 10 分钟 8 次，能命中；正常配置错误（token 抄错）
    通常 1-2 次注册尝试，不误报。上限 10000 防止环境变量把 deque 撑大。
    """
    try:
        _v = int(os.environ.get("RUNTIME_CRED_REJECT_ALARM_THRESHOLD", "5"))
        return _v if 1 <= _v <= 10000 else 5
    except (TypeError, ValueError):
        return 5


def _cred_reject_max_keys() -> int:
    """状态表容量上限（env 可调）：未认证请求可构造无限 (ip, hash8)，必须封顶。"""
    try:
        _v = int(os.environ.get("RUNTIME_CRED_REJECT_MAX_KEYS", "2048"))
        return _v if 1 <= _v <= 100000 else 2048
    except (TypeError, ValueError):
        return 2048


def _cred_reject_metric_series_max() -> int:
    """Prometheus 标签组合上限（env 可调）。"""
    try:
        _v = int(os.environ.get("RUNTIME_CRED_REJECT_MAX_SERIES", "500"))
        return _v if 1 <= _v <= 100000 else 500
    except (TypeError, ValueError):
        return 500


def _cred_reject_prune_interval(window: float) -> float:
    """全表淘汰的最小间隔（秒）：容量未超限时不接待每个新 key 都扫一遍。

    未认证请求可以无限构造 (ip, hash8)（每个新 key 都会走到这里），逐 key O(N) 扫描
    等于把一次伪造请求放大成 2048 次字典比较。摊还到 60s 一次；容量超限时仍**立即**淘汰
    （见 `_prune_cred_reject_state`），内存上限不受摊还影响。
    """
    return max(60.0, window / 10.0)


def _prune_cred_reject_state(now_ts: float, window: float) -> None:
    """调用方须持有 `_CRED_REJECT_LOCK`：淘汰过期 key，容量超限时按插入序丢最旧。

    按 `_cred_reject_prune_interval` 时间摊还：未到间隔且未超容量时直接返回（不扫表）；
    容量达上限时不受间隔约束（先按插入序淘汰最旧，保证有界）。
    """
    global _CRED_REJECT_LAST_PRUNE
    if not _CRED_REJECT_STATE:
        _CRED_REJECT_LAST_PRUNE = now_ts
        return
    _max = _cred_reject_max_keys()
    if (len(_CRED_REJECT_STATE) < _max
            and (now_ts - _CRED_REJECT_LAST_PRUNE) < _cred_reject_prune_interval(window)):
        return
    _CRED_REJECT_LAST_PRUNE = now_ts
    for _k in [k for k, s in _CRED_REJECT_STATE.items()
               if (now_ts - s.get("last_seen", 0.0)) > window]:
        _CRED_REJECT_STATE.pop(_k, None)
    while len(_CRED_REJECT_STATE) >= _max:
        _oldest = next(iter(_CRED_REJECT_STATE), None)
        if _oldest is None:
            break
        _CRED_REJECT_STATE.pop(_oldest, None)


def _cred_metric_ip_bucket(ip: str) -> str:
    """把来源 IP 归一为网段（IPv4 /24、IPv6 /48），去掉高基数原始 IP 标签。"""
    try:
        import ipaddress
        _a = ipaddress.ip_address(ip)
        _p = 24 if _a.version == 4 else 48
        return str(ipaddress.ip_network(f"{_a}/{_p}", strict=False))
    except (ValueError, TypeError):
        return "unknown"


def _cred_metric_series_remove(key: tuple) -> None:
    """回收组合时**同步移除 Prometheus child**（child 不存在则吞异常）。

    Issue #3878 第四轮复审 Required：`_m.labels(...).inc()` 每出现一个新组合就在 insight
    `CollectorRegistry` 里新增一个 child，prometheus_client 不随组合「过期」自动回收它。
    此前回收只 pop 内部字典，暴露时序与 registry 内存仍随组合轮换线性增长（复审实测
    dict=500 而 registry child=19,999），等于撤掉「未认证请求不得打爆时序基数」的不变量。
    现在淘汰组合必定连带 remove：暴露时序集合 ≡ 字典（≤MAX_SERIES + overflow 变体）。
    """
    _m = _CRED_REJECT_METRICS
    if _m is None:
        return
    try:
        _ipb, _hb, _d = key
        _m.remove(_ipb, _hb, _d)
    except Exception as _me:
        log.debug(f"credential reject metric remove skipped: {_me}")


def _cred_metric_series_prune(now_ts: float, window: float) -> None:
    """调用方须持有 `_CRED_REJECT_METRIC_LOCK`：回收窗口内无事件的标签组合。

    与告警同窗口（`RUNTIME_CRED_REJECT_ALARM_WINDOW`）：窗口内还有拒绝的组合同一时间
    序列仍在被 inc，必须保留；超过窗口没再出现的组合已不在任何告警窗口内，可以回收换
    新组合进来。按 `_cred_reject_prune_interval` 摊还，避免每个新组合都 O(N) 扫一遍。
    淘汰时连带移除 registry child（`_cred_metric_series_remove`）——只清字典会让 child
    泄漏，`/metrics` 时序与内存重新无界（第四轮复审 Required 的成因）。
    """
    global _CRED_REJECT_METRIC_LAST_PRUNE
    if not _CRED_REJECT_METRIC_SERIES:
        _CRED_REJECT_METRIC_LAST_PRUNE = now_ts
        return
    if (now_ts - _CRED_REJECT_METRIC_LAST_PRUNE) < _cred_reject_prune_interval(window):
        return
    _CRED_REJECT_METRIC_LAST_PRUNE = now_ts
    for _k in [k for k, ts in _CRED_REJECT_METRIC_SERIES.items()
               if (now_ts - ts) > window]:
        _CRED_REJECT_METRIC_SERIES.pop(_k, None)
        _cred_metric_series_remove(_k)


def _cred_metric_labels(ip: str, hash8: str, diag: str,
                        now_ts: float | None = None) -> tuple[str, str, str]:
    """指标标签归一 + 基数上限：超限组合归入 overflow 哨兵，时序基数保持有界。

    达上限时先按窗口回收陈旧组合（`_cred_metric_series_prune`），仍有窗口内活跃组合占满
    才折叠 overflow——避免长跑进程累计过组合后新事件永久失去定位能力。
    """
    import time as _time
    _now = _time.time() if now_ts is None else float(now_ts)
    _ipb = _cred_metric_ip_bucket(ip)
    _hb = (hash8 or "")[:2].lower() or "unknown"
    _d = (diag or "").strip().lower()
    if _d not in ("revoked", "unknown"):
        _d = "other"
    _key = (_ipb, _hb, _d)
    with _CRED_REJECT_METRIC_LOCK:
        if _key in _CRED_REJECT_METRIC_SERIES:
            _CRED_REJECT_METRIC_SERIES[_key] = _now
            return _ipb, _hb, _d
        if len(_CRED_REJECT_METRIC_SERIES) >= _cred_reject_metric_series_max():
            _cred_metric_series_prune(_now, _cred_reject_window())
        if len(_CRED_REJECT_METRIC_SERIES) >= _cred_reject_metric_series_max():
            return "overflow", "overflow", _d
        _CRED_REJECT_METRIC_SERIES[_key] = _now
    return _ipb, _hb, _d


def _cred_reject_window() -> float:
    """聚合告警滑动窗口（秒）与抑制窗口（每 key 两次聚合告警的最小间隔）。"""
    try:
        _v = float(os.environ.get("RUNTIME_CRED_REJECT_ALARM_WINDOW", "600"))
        return _v if _v > 0 else 600.0
    except (TypeError, ValueError):
        return 600.0


def _cred_reject_metrics():
    """惰性 Prometheus 接线：`grape_runtime_credential_rejected_total{ip_bucket,hash_bucket,diag}`。

    标签为归一后的网段/固定桶/诊断枚举（非原始 ip/hash），叠加标签组合上限后才 inc，
    避免未认证请求把时序基数打爆。复用 insight observability 的独立 registry（函数级
    import 对齐 event_store.py 既有手法，不新增模块级跨域边）；prometheus_client 不可用
    时本次返回 None（不永久置 False，后续调用可重试）。
    """
    global _CRED_REJECT_METRICS
    if _CRED_REJECT_METRICS is not None:
        return _CRED_REJECT_METRICS
    with _CRED_REJECT_METRICS_LOCK:
        if _CRED_REJECT_METRICS is None:
            try:
                from prometheus_client import Counter
                from src.domains.insight.observability import registry as _obs_registry
                _CRED_REJECT_METRICS = Counter(
                    "grape_runtime_credential_rejected_total",
                    "Runtime credential rejections at auth, labeled by normalized ip "
                    "bucket, token hash bucket and credential diagnosis.",
                    ["ip_bucket", "hash_bucket", "diag"], registry=_obs_registry)
            except Exception as _me:
                log.debug(f"credential reject prometheus wiring skipped: {_me}")
                return None
    return _CRED_REJECT_METRICS


def _record_credential_rejection(ip: str, hash8: str, diag: str, now_ts: float | None = None) -> dict:
    """滑动窗口计数 + 阈值聚合告警。

    返回 `{"count_in_window": int, "burst_alarm": bool}`——`burst_alarm=True` 表示本次
    恰好触发一条聚合 ERROR（每 (ip,hash8) 每窗口至多一条，抑制期内计数继续、不再出声）。
    """
    import time as _time
    _now = _time.time() if now_ts is None else float(now_ts)
    _window = _cred_reject_window()
    _threshold = _cred_reject_threshold()
    _count = 0
    _due = False
    with _CRED_REJECT_LOCK:
        _st = _CRED_REJECT_STATE.get((ip, hash8))
        if _st is None:
            _prune_cred_reject_state(_now, _window)
            _st = {"events": collections.deque(maxlen=max(_threshold + 16, 32)),
                   "last_alarm": 0.0, "last_seen": _now}
            _CRED_REJECT_STATE[(ip, hash8)] = _st
        _st["last_seen"] = _now
        _events = _st["events"]
        while _events and (_now - _events[0]) > _window:
            _events.popleft()
        _events.append(_now)
        _count = len(_events)
        if _count >= _threshold and (_now - _st["last_alarm"]) >= _window:
            _st["last_alarm"] = _now
            _due = True
    _m = _cred_reject_metrics()
    if _m:
        _ipb, _hb, _d = _cred_metric_labels(ip, hash8, diag, now_ts=_now)
        try:
            _m.labels(ip_bucket=_ipb, hash_bucket=_hb, diag=_d).inc()
        except Exception as _me:
            log.debug(f"credential reject metric inc failed: {_me}")
    if _due:
        log.error(
            f"runtime credential rejected burst: {_count} rejection(s) within {_window:.0f}s "
            f"from ip={ip} hash={hash8} diag={diag} — likely a revoked/rotated credential "
            f"still retrying register/heartbeat on one worker; re-issue it on the console "
            f"(device/credential matched by hash prefix) or stop that worker")
    return {"count_in_window": _count, "burst_alarm": _due}


def _log_safe(value, limit: int) -> str:
    """日志字段清洗：剔除控制字符（防换行伪造日志行）并按上限截断。"""
    return "".join(ch for ch in str(value or "") if ch.isprintable())[:limit]


def _request_body_fields(request: Request) -> tuple[str, list, list]:
    """拒绝日志的请求体线索（best-effort）：device_name / 引擎名 / runtime_ids。

    FastAPI 在 solve_dependencies 之前已 `await request.body()` 缓存（0.162 实证），
    同步依赖可直接读 `_body`；GET/无 body 端点与旧版行为差异均回落空值。任何解析
    失败都不影响 401 主链路。
    """
    _device, _engines, _rids = "", [], []
    try:
        import json as _json
        _raw = getattr(request, "_body", None)
        if not _raw:
            return _device, _engines, _rids
        _bd = _json.loads(_raw if isinstance(_raw, (str, bytes)) else "")
        if not isinstance(_bd, dict):
            return _device, _engines, _rids
        _device = _log_safe(_bd.get("device_name"), 80)
        _engines = [_log_safe((r or {}).get("name"), 64)
                    for r in (_bd.get("runtimes") or [])[:8]
                    if isinstance(r, dict) and (r or {}).get("name")][:8]
        _rids = [x for x in (_bd.get("runtime_ids") or [])[:8]
                 if isinstance(x, int)][:8]
    except Exception as _be:
        log.debug(f"credential reject body fields skipped: {_be}")
    return _device, _engines, _rids


def _credential_row_by_hash(h: str):
    """按 token hash 取凭据行（**不过滤 status**）：返回 (id, name, device_name, status) 或 None。

    认证与拒绝诊断共用这一次查询（Issue #3878 复审 Minor）：401 路径此前对同一 hash 查
    两次凭据行（先 `status='active'`、再诊断不限 status）再加一次引擎行，持两把 db_lock；
    伪造 `rta_` token 的洪泛把一次认证失败放大成 3× 读并在同一把锁上串行。查一次，两个
    用途共用结果（status 是否 active 由调用方判）。
    """
    with _dbreg.read_cursor_for("runtime") as c:
        c.execute("SELECT id, name, device_name, status FROM runtime_credentials "
                  "WHERE token_hash=?", (h,))
        return c.fetchone()


def _credential_reject_diag(row) -> tuple[str, str, list]:
    """由**已查出的**凭据行构造拒绝诊断：返回 (diag, cred_hint, candidate_engines)。

    - 未命中（row=None）→ `diag=unknown`（token 抄错或凭据已被物理删除），不再回查一次。
    - 命中非 active 行 → `diag=revoked`，带出凭据 id/name/device_name 与其引擎行
      （id+name，运维对表引擎）；命中的 status 其它值原样带出。
    - 引擎行只在命中凭据时才查一次（未知 token 的洪泛不会额外打库）。
    """
    if not row:
        return "unknown", "", []
    try:
        _status = (row[3] or "").strip().lower() or "unknown"
        _hint = (f"cred id={row[0]} name={row[1]!r} device={_log_safe(row[2], 80) or '-'} "
                 f"status={row[3]}")
        with db_lock:
            c = db.cursor()
            c.execute("SELECT id, name FROM agent_runtimes WHERE credential_id=? "
                      "ORDER BY id LIMIT 8", (row[0],))
            _engines = [[e[0], e[1]] for e in c.fetchall()]
        return _status, _hint, _engines
    except Exception as _de:
        log.debug(f"credential reject diagnosis skipped: {_de}")
        return "unknown", "", []


def _credential_reject_fields(request: Request, token: str, hash8: str, row=None,
                              diag_override: str | None = None) -> str:
    """拒绝留痕的 #3878 定位字段串（**不写日志**，由 `_reject_credential` 并入摘要）。

    顺带把本次拒绝计入 (ip, hash8) 滑动窗口与 Prometheus 计数——指标/告警独立于
    #4347 的日志节流，被摘要抑制掉的拒绝仍在计数里可见（burst 阈值照常出声）。
    `row` 为 `_auth_credential` 已查出的凭据行（同一次查询复用，不重复打库）。
    """
    ip = _client_ip(request)
    ua = (request.headers.get("User-Agent", "") or "")[:120]
    device_name, engines, runtime_ids = _request_body_fields(request)
    if diag_override is None:
        diag, cred_hint, cand_engines = _credential_reject_diag(row)
    else:
        diag, cred_hint, cand_engines = diag_override, "", []
    try:
        _record_credential_rejection(ip, hash8, diag)
    except Exception as _me:
        log.debug(f"credential reject metric/count skipped: {_me}")
    if diag_override == "bad_prefix":
        cred_part = "reason=not_rta_credential"
    else:
        cred_part = cred_hint or "cred=unknown(no row for this hash)"
    try:
        from src.domains.insight.public import token_fingerprint
        fp = token_fingerprint(token) if token else "-"
    except Exception:  # noqa: BLE001 - 指纹不可用只占位，不阻断拒绝
        fp = "-"
    method = (request.method or "").upper()
    _path = request.url.path if request.url else ""
    try:
        from src.domains.insight.public import clean_runtime_credential_path
        _path = clean_runtime_credential_path(_path)
    except Exception:  # noqa: BLE001 - 归一不可用时沿用原值
        pass
    if diag_override == "bad_prefix":
        reason = "bad_prefix"
    elif row is None:
        reason = "not_found"
    else:
        reason = "inactive"
    _cred_id = int(row[0]) if row else 0
    _cred_status = str(row[3] or "") if row else ""
    fields = (f" fp={fp} ip={ip} method={method} path={_path}"
              f" cred_id={_cred_id or '-'} status={_cred_status or 'none'} reason={reason}"
              f" hash={hash8} ua={ua!r}"
              f" device_name={device_name or '-'} engines={engines} runtime_ids={runtime_ids}"
              f" {cred_part}")
    if cand_engines:
        fields += f" candidate_engines={cand_engines}"
    return fields


def _reject_credential(request: Request, ip: str, token: str, row, hash8: str,
                       diag_override: str | None, detail_401: dict) -> NoReturn:
    """401 拒绝统一出口：Issue #4347 预算/封禁 + Issue #3878 定位字段与聚合告警。

    两条既有能力**合成一条 WARNING**：
    - #4347 侧：计入 IP 失败预算（>10/min → 429 + Retry-After；>60/h → 短期封禁），
      拒绝日志每 IP 每 60s 至多一条摘要（窗口累计次数 / 首末时间 / prefix / endpoint
      集合），保留 `runtime credential rejected` 前缀兼容既有 Loki/Grafana 检索；
    - #3878 侧：摘要追加 hash 前 8 位 / UA / device_name / 引擎名 / runtime_ids /
      候选凭据诊断与引擎行，并按 (ip, hash8) 做滑动窗口聚合告警与 Prometheus 计数。
    同一事件只写一条：分别写两条既破坏 #3878 复审要求的「拒绝日志恰好一条」，也会把
    #4347 刚压下去的 741 条/小时刷屏重新放大。

    `hash8` 由调用方给定（真实凭据取 sha256 前 8 位；非 `rta_` 前缀固定 `badprefix`，
    不拿任意字符串当聚合/指标标签，避免键空间无界）。
    """
    if diag_override == "bad_prefix":
        reason = "bad_prefix"
    elif row is None:
        reason = "not_found"
    else:
        reason = "inactive"
    credential_id = int(row[0]) if row else 0
    credential_status = str(row[3] or "") if row else ""
    method = (request.method or "").upper()
    ip_log = _client_ip(request)
    _path = request.url.path if request.url else ""
    _record = None
    fp = "none"
    try:
        from src.domains.insight.public import (
            clean_runtime_credential_ip,
            clean_runtime_credential_path,
            record_runtime_credential_reject,
            token_fingerprint,
        )
        ip_log = clean_runtime_credential_ip(ip_log)
        _path = clean_runtime_credential_path(_path)
        fp = token_fingerprint(token) if token else "none"
        _record = record_runtime_credential_reject
    except Exception as _ie:  # noqa: BLE001 - 诊断不可用不改变 401 语义
        log.debug(f"runtime credential reject diagnostics unavailable: {_ie}")
    fields = _credential_reject_fields(request, token, hash8, row, diag_override)
    outcome = auth_failure_gate.record_failure(ip, fp, request.url.path)
    if outcome.log_line:
        log.warning(outcome.log_line + fields)
    if _record is not None:
        try:
            _record(token=token, ip=ip_log, method=method, path=_path, reason=reason,
                    credential_id=credential_id, credential_status=credential_status)
        except Exception as _le:  # noqa: BLE001 - 落库失败不影响 401
            log.debug(f"runtime credential reject ledger skipped: {_le}")
    if outcome.retry_after:
        raise _auth_throttled_exc(outcome.retry_after)
    raise HTTPException(status_code=401, detail=detail_401)


def _auth_credential(request: Request) -> int:
    """解析 Authorization: Bearer *** → sha256 → 查 runtime_credentials 并校验 status=active。返回 credential_id。

    Issue #4347：鉴权失败计入 IP 失败预算——同 IP >10 次/分钟 → 429（Retry-After）；
    1 小时累计 >60 次 → 短期封禁（封禁期内直接 429）。只计鉴权失败，成功注册/心跳不受影响。
    Issue #3878：拒绝留痕补齐可对表定位字段（hash 前 8 位 / UA / device_name / 引擎名 /
    候选凭据诊断）并按 (ip, hash8) 聚合告警 + Prometheus 计数；诊断复用同一次凭据查询
    （`_credential_row_by_hash` 一次查回 status，避免把 401 放大成 3 次读）。
    Issue #3751：拒绝日志补 fp/method/path/cred_id/status/reason，并 best-effort 落
    一条拒绝事实台账（401 语义不变；匿名探测只 debug、不入台账）。
    """
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    ip = _auth_failure_key(request)
    _banned = auth_failure_gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned)
    if not token:
        try:
            log.debug(f"runtime credential rejected: anonymous request ip={_client_ip(request)}")
        except Exception:  # noqa: BLE001 - 日志失败不得影响 401
            pass
        raise HTTPException(status_code=401,
                            detail={"code": 401, "message": "invalid runtime credential"})
    if not token.startswith("rta_"):
        _reject_credential(request, ip, token, None, "badprefix", "bad_prefix",
                           {"code": 401, "message": "invalid runtime credential"})
    h = hashlib.sha256(token.encode()).hexdigest()
    row = _credential_row_by_hash(h)
    if row and (row[3] or "") == "active":
        return row[0]
    _reject_credential(request, ip, token, row, h[:8], None,
                       {"code": 401, "message": "runtime credential revoked or not found"})


@dataclass
class CredentialContext:
    """[沙箱迁移] 认证层返回的凭证对象——一次查表，认证 + 授权两层消费（i7 移植）。

    scope/owner 等字段来自 runtime_credentials 表（token 签发时写死），
    不是来自注册请求体——注册请求不能篡改 scope。
    """
    id: int
    scope: str
    owner_name: str
    owner_id: str
    repo_key: str


def _require_credential_ctx(request: Request) -> CredentialContext:
    """[沙箱迁移] 完整凭证上下文（新调用方）。

    解析 Authorization: Bearer rta_*** → sha256 → 查 runtime_credentials(status=active)。
    user scope 时关联 mgmt 的账号表解析 owner_id 为数值 ID（经 mgmt.public，不直查）。
    Issue #4347：鉴权失败同样计入 IP 失败预算（429/短期封禁），拒绝日志按 IP 聚合。
    Issue #3751：本路径 401 原先零日志，现与 `_auth_credential` 共用同一拒绝出口
    （`_reject_credential`）：同口径日志 + 拒绝事实台账，不再零痕迹。
    """
    token = (request.headers.get("Authorization", "") or "").replace("Bearer ", "").strip()
    ip = _auth_failure_key(request)
    _banned = auth_failure_gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned)
    if not token:
        try:
            log.debug(f"runtime credential rejected: anonymous request ip={_client_ip(request)}")
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=401,
                            detail={"code": 401, "message": "invalid runtime credential"})
    if not token.startswith("rta_"):
        _reject_credential(request, ip, token, None, "badprefix", "bad_prefix",
                           {"code": 401, "message": "invalid runtime credential"})
    h = hashlib.sha256(token.encode()).hexdigest()
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, scope, owner_name, owner_id, repo_key "
            "FROM runtime_credentials WHERE token_hash=? AND status='active'", (h,))
        row = c.fetchone()
        _ua_id = None
        if row and (row[1] or "").strip().lower() == "user" and (row[2] or ""):
            try:
                from src.domains.mgmt import public as _mg_ua
                _ua_id = _mg_ua.active_account_id_by_username(row[2]) or None
            except Exception as _e_ua:  # noqa: BLE001
                log.warning(f"whoami ctx: owner id resolution failed ({_e_ua})")
        if row:
            row = (row[0], row[1], row[2], row[3], row[4], _ua_id)
    if not row:
        _diag_row = _credential_row_by_hash(h)
        _reject_credential(request, ip, token, _diag_row, h[:8], None,
                           {"code": 401, "message": "runtime credential revoked or not found"})
    _scope = (row[1] or "global").strip().lower()
    if _scope == "user" and row[5]:
        _owner_id = str(row[5])
    else:
        _owner_id = row[3] or ""
    return CredentialContext(
        id=row[0],
        scope=_scope,
        owner_name=row[2] or "",
        owner_id=_owner_id,
        repo_key=row[4] or "",
    )


def _valid_ip_literal(value: str) -> str:
    """仅接受合法 IP 字面量并归一化；非法值返回空串。"""
    try:
        import ipaddress
        return str(ipaddress.ip_address((value or "").strip()))
    except (ValueError, TypeError):
        return ""


def _cred_trusted_proxies() -> list:
    """受信反代网段（env `TRUSTED_PROXY_IPS`，逗号分隔 IP/CIDR，默认仅回环）。

    与账号体系 `mgmt.routes.grape_auth._get_client_ip`（D46 P2-1）**同一个 env 名**，
    运维配一处即对两处生效；本函数多支持 CIDR（反代集群网段），非法项静默忽略（env
    写错不至于让整条认证链路 500）。**本域内它是唯一信任来源**：`_client_ip`（展示/
    指标分桶）与 `_auth_failure_key`（#4347 限流/封禁键）都只认这里，避免两处对 XFF
    的信任口径分叉。

    - 未设置该 env → 默认 `127.0.0.0/8,::1`：覆盖 `deploy/nginx-grape*.conf` 的
      「同机 nginx 反代」形态（peer 是回环），开箱即为真实客户端 IP；
    - 显式设为空串 → 一律不采信 XFF（只认 TCP 对端），用于「无受信反代」的暴露部署。
    """
    try:
        import ipaddress
        _nets = []
        for _item in (os.environ.get("TRUSTED_PROXY_IPS", "127.0.0.0/8,::1")
                      or "").split(","):
            _s = _item.strip()
            if not _s:
                continue
            try:
                _nets.append(ipaddress.ip_network(_s, strict=False))
            except (ValueError, TypeError):
                continue
        return _nets
    except Exception as _pe:
        log.debug(f"trusted proxy list skipped: {_pe}")
        return []


def _is_trusted_proxy(ip: str, nets: list) -> bool:
    """`ip` 是否落在受信反代网段内（非法字面量一律视为不可信）。"""
    try:
        import ipaddress
        _a = ipaddress.ip_address(ip)
    except (ValueError, TypeError):
        return False
    return any(_a in _n for _n in nets)


def _client_ip(request: Request) -> str:
    """解析来源 IP（XFF 仅在直连 peer 是受信反代时采信，防伪造轮换 ip_bucket）。

    第四轮复审 Minor 修前：无条件信任客户端自带的 XFF 首段 → 任何请求只要自带
    `X-Forwarded-For` 就能自由轮换 `ip_bucket`（配随机 `rta_` token 连 `hash_bucket`
    一起换），是上一轮指标组合基数增长的实际放大器。现在：
      1. 直连 peer 必须在 `TRUSTED_PROXY_IPS`（默认回环）内，否则整段 XFF 丢弃，
         直接返回 peer —— 公网直连无法伪造来源；
      2. 采信时从**右往左**逐跳跳过受信反代，取第一个非受信 hop 作为客户端：本仓
         `deploy/nginx-grape*.conf` 已改为覆盖式 `X-Forwarded-For $remote_addr`（#4347），
         但外部/前置反代仍可能是「追加」语义（`$proxy_add_x_forwarded_for`），最左段
         可被客户端伪造，取首段等于把信任交回给攻击者；
      3. 非法字面量/缺失一律回落 peer（peer 也非法则 unknown）。
    聚合与指标均已按网段/固定桶归一，不以原始 XFF 文本作为高基数标签
    （见 multi-runtime-instance-design §3.2）。
    """
    _peer = _valid_ip_literal(request.client.host if request.client else "")
    xff = (request.headers.get("X-Forwarded-For", "") or "").strip()
    if not _peer:
        return "unknown"
    if not xff:
        return _peer
    _nets = _cred_trusted_proxies()
    if not _nets or not _is_trusted_proxy(_peer, _nets):
        return _peer
    _hops = [_h for _h in (_valid_ip_literal(_p) for _p in xff.split(",")) if _h]
    for _hop in reversed(_hops):
        if not _is_trusted_proxy(_hop, _nets):
            return _hop
    return _peer


def _auth_failure_key(request: Request) -> str:
    """鉴权失败预算/封禁唯一键：默认 TCP 对端；仅可信代理才采信 X-Forwarded-For。

    客户端可自带/轮换 `X-Forwarded-For`，直接采信会让攻击者绕过计数或伪造他人
    IP 触发封禁（复用 `grape_auth._get_client_ip` 的 P2-1 范式）。与 `_client_ip`
    **共用同一套信任判定**（`_cred_trusted_proxies`，支持 IP/CIDR，从右往左跳过受信
    反代后取第一个非受信 hop），避免两处对 XFF 的信任口径分叉：限流键采信伪造段即
    等于把「换 IP 绕预算 / 伪造受害方 IP 触发封禁」重新打开。

    peer 非 IP 字面量（TestClient 的 `testclient`）原样作为键——保持就地形态的预算
    计数稳定；空 peer 返回空串（预算侧按 ip=unknown 只留痕、不计数）。
    """
    peer = request.client.host if request.client else ""
    if not peer:
        return ""
    _peer = _valid_ip_literal(peer)
    if not _peer:
        return peer
    xff = (request.headers.get("X-Forwarded-For", "") or "").strip()
    _nets = _cred_trusted_proxies()
    if not xff or not _nets or not _is_trusted_proxy(_peer, _nets):
        return _peer
    _hops = [_h for _h in (_valid_ip_literal(_p) for _p in xff.split(",")) if _h]
    for _hop in reversed(_hops):
        if not _is_trusted_proxy(_hop, _nets):
            return _hop
    return _peer


def _auth_throttled_exc(retry_after: int) -> HTTPException:
    """429（带 Retry-After 头）：分钟失败预算超限，或小时累计超限进入的短期封禁期内。"""
    return HTTPException(
        status_code=429,
        detail={"code": 429,
                "message": "too many runtime auth failures from this address, retry later",
                "retry_after": retry_after},
        headers={"Retry-After": str(retry_after)})


class RuntimeRegBody(BaseModel):
    device_name: str = ""
    cli_version: str = ""
    runtimes: list[dict] = []
    local_skills: list[dict] = []


class RuntimeInfo(BaseModel):
    name: str
    version: str = ""
    healthy: bool = True


class LogLineBody(BaseModel):
    ts: str = ""
    level: str = ""
    message: str = ""


class HeartbeatBody(BaseModel):
    """心跳 body。

    Issue（心跳双写覆盖指标）：worker 有两个心跳循环——完整心跳带 metrics，
    `_presence_heartbeat_loop` 的最小在线态心跳**不带**。旧模型把缺省值定为 0.0 并
    无条件 UPDATE，于是最小心跳每 15~20s 就把真实 cpu/mem/disk 刷成 0，看板来回跳
    「有数据 → 全 0」。现在缺省为 None，服务端只更新**真的上报了**的列。
    """

    runtime_ids: list[int] = []
    cpu_percent: float | None = None
    memory_percent: float | None = None
    disk_percent: float | None = None
    disk_avail_bytes: int | None = None
    disk_total_bytes: int | None = None
    disk_inode_avail: int | None = None
    disk_inode_total: int | None = None
    tmp_percent: float | None = None
    bandwidth_percent: float | None = None
    bandwidth_mbps: float | None = None
    load_avg: str | None = None
    spec: str = ""
    acp_state_db_bytes: float = 0.0
    acp_state_db_cleanup_counts: str = ""
    acp_state_db_bytes_freed_total: float = 0.0
    acp_resume_skipped_total: int = 0
    tmp_janitor_removed_items_total: int | None = None
    tmp_janitor_removed_bytes_total: float | None = None
    codearts_tasks_residual_dirs: int | None = None
    codearts_tasks_residual_bytes: float | None = None
    log_lines: list[LogLineBody] = []
    probe_results: dict = {}


def _merge_workspace_identity(task: dict, identity: dict | None) -> bool:
    """Issue #2136：把工作区身份并入任务开始事件 payload（按 event_seq 定位）。

    形状构造/合并共用 event_store 唯一实现（嵌套 + 顶层 head_sha/submodule_status）。
    返回 False 表示未写入（空身份/无 event_seq/合并失败），调用方据此告警，
    不再静默丢弃审计字段。
    """
    if not isinstance(identity, dict) or not identity:
        return False
    _seq = (task or {}).get("event_seq")
    if not _seq:
        return False
    try:
        from src.domains.runtime.event_store import merge_workspace_identity
        return merge_workspace_identity(_seq, identity)
    except Exception as e:  # noqa: BLE001 - 审计字段写入失败不得拖垮任务
        log.warning(f"workspace identity merge failed seq={_seq}: {e}")
        return False


class TaskStartBody(BaseModel):
    workspace_identity: dict | None = None


class ProgressBody(BaseModel):
    summary: str = ""
    step: int = 0
    total: int = 0


class MessagesBody(BaseModel):
    messages: list = []


class RecoverOrphansBody(BaseModel):
    """Issue #1750：worker 自报活跃任务白名单（可选）。

    调用方（worker）在请求体里显式携带内存 active_tasks 的 task id；命中白名单的
    任务视为「worker 自认仍在执行」，直接 skipped_active，优先于年龄闸门与活跃窗口。
    旧版 worker 发空 body → 默认空列表，行为等同现状（字段可选、平滑兼容）。
    """
    active_task_ids: list[str] = []


class UsageBody(BaseModel):
    """LLM 用量上报。

    字段语义(设计文档 §3.2):一个任务可多轮、多模型 → 每次上报是一条记录,
    **追加**落 obs_llm_usage,不再覆盖 agent_tasks.usage_json(会话续接指针)。
    """
    provider: str = ""
    model: str = ""
    input: int = 0
    output: int = 0
    cache: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    turn: int = 0
    cost_usd: float | None = None
    cost_status: str = ""
    source: str = ""


class CompleteBody(BaseModel):
    result_text: str = ""
    exit_code: int = 0
    session_id: str = ""
    work_dir: str = ""
    engine: str = ""
    run_token: str = ""  # Step 4：认领时刻 started_at，补报守卫
    # Issue #5281：引擎 turn/stream 级 error 帧（一手失败证据），服务端据此写
    # failure_info.message 并标记 error_source；旧 worker 不传则空列表，行为不变。
    task_errors: list[str] = []
    # Issue #5370：worker 侧已核实「输出含拒绝写证据 ∧ 工作区无 git 改动/commit」。
    # 服务端据此按 fail-closed 改记 codearts_write_denied（旧 worker 不传 = False，行为不变）。
    write_denied: bool = False


class FailBody(BaseModel):
    error: str = ""
    failure_reason: str = ""
    exit_code: int = -1
    run_token: str = ""
    error_code: str = ""


class RequeueBody(BaseModel):
    """Issue #4449：容量预检排队回队。`force=True` 跳过 #1071 活跃度守卫。

    `run_token`（= 认领时刻 `started_at`，与 FailBody 同语义）：代次乐观条件，
    防止 requeue 的客户端重试（retries=4）在任务被重新 claim 后再次回队。
    """
    force: bool = False
    run_token: str = ""
    queue_wait: str = ""



def _require_credential(request: Request) -> int:
    return _auth_credential(request)



def _resolve_probe_fresh_window() -> int:
    """解析 register healthy-guard 探活新鲜窗口（秒）。

    默认 2×RUNTIME_PROBE_INTERVAL（interval 默认 600s → 窗口 1200s）；
    RUNTIME_PROBE_FRESH_WINDOW 可显式覆盖。非法值（非整数/非正数/超范围）
    回退默认并告警，不抛异常——否则守卫会静默失效（#837 Suggested-1，
    对齐 acp_bootstrap._resolve_acp_check_timeout 模式）。
    """
    _interval_raw = (os.environ.get("RUNTIME_PROBE_INTERVAL") or "").strip()
    _interval = 600
    if _interval_raw:
        try:
            _val = int(_interval_raw)
        except ValueError:
            log.warning(f"RUNTIME_PROBE_INTERVAL 非法值 '{_interval_raw}'（非整数），回退默认 600s")
            _val = 600
        if _val < 1 or _val > 86400:
            log.warning(f"RUNTIME_PROBE_INTERVAL 非法值 '{_interval_raw}'（超出 1~86400 范围），回退默认 600s")
        else:
            _interval = _val
    _default = 2 * _interval
    _raw = (os.environ.get("RUNTIME_PROBE_FRESH_WINDOW") or "").strip()
    if not _raw:
        return _default
    try:
        _window = int(_raw)
    except ValueError:
        log.warning(f"RUNTIME_PROBE_FRESH_WINDOW 非法值 '{_raw}'（非整数），回退默认 {_default}s")
        return _default
    if _window < 1 or _window > 86400:
        log.warning(f"RUNTIME_PROBE_FRESH_WINDOW 非法值 '{_raw}'（超出 1~86400 范围），回退默认 {_default}s")
        return _default
    return _window



def _parse_ri_platform(ri_raw) -> str:
    """[沙箱迁移] 从 runtime_info JSON 提取 platform（cloud_worker 注册的云引擎元数据，i7 移植）。"""
    try:
        import json as _json
        _ri = _json.loads(ri_raw) if isinstance(ri_raw, str) and ri_raw.strip() else (ri_raw or {})
        return (_ri.get("platform") or "").strip() if isinstance(_ri, dict) else ""
    except Exception:
        return ""

@router.post("/register", operation_id="runtime_register", summary="Register worker engines", description="Worker credential auth + idempotent agent_runtimes upsert by instance key; returns authoritative runtime ids.")
def runtime_register(body: RuntimeRegBody, request: Request, credential_id: int = Depends(_require_credential)):
    """凭据校验 + 按实例键 upsert agent_runtimes（幂等），返回 server 权威 runtime IDs。

    多实例键（multi-runtime-instance-design §3.1）：每台 worker（凭据）对每个引擎独占一行，
    多 worker 注册同名引擎并存，互不覆盖 cli_path/version/credential_id。
    """
    registered = []
    client_ip = _client_ip(request)
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id FROM runtime_credentials WHERE id=? AND status='active'", (credential_id,))
        if not c.fetchone():
            raise HTTPException(status_code=401, detail={"code": 401, "message": "runtime credential revoked or not found"})
        c.execute("UPDATE runtime_credentials SET device_name=?, last_seen_at=?, last_ip=? WHERE id=?",
                  (body.device_name, datetime.now(timezone.utc).isoformat(), client_ip, credential_id))
        c.execute("SELECT scope, owner_name, owner_id, repo_key, org_id FROM runtime_credentials WHERE id=?", (credential_id,))
        cred_row = c.fetchone()
        cred_scope = (cred_row[0] if cred_row and cred_row[0] else "global").strip().lower()
        owner_id = (cred_row[2] or "") if cred_row else ""
        cred_repo_key = (cred_row[3] or "") if cred_row else ""
        _raw_org = cred_row[4] if cred_row else None
        try:
            _org_txt = "" if _raw_org is None else str(_raw_org).strip()
            cred_org_id = int(_org_txt) if _org_txt not in ("", "None") else 0
        except (TypeError, ValueError):
            cred_org_id = 0
        if cred_scope == "user" and cred_row and cred_row[1]:
            try:
                from src.domains.mgmt import public as _mgmt_public_acc
                _aid = _mgmt_public_acc.account_id_by_username_first_any(cred_row[1], cursor=c)
                if _aid:
                    owner_id = _aid
            except Exception as _acc_e:
                log.debug(f"register owner_id align by username skipped ({cred_row[1]}): {_acc_e}")
        from src.domains.runtime.public import ensure_credential_uid, rebase_engine_uid_references
        from src.kernel.engine_uid import derive_engine_uid, cloud_anchor_from_runtime_info
        _cred_uid = ensure_credential_uid(credential_id, c)
        skills_by_name = {}
        for ls in body.local_skills or []:
            eng = (ls.get("engine") or "").strip().lower()
            if eng:
                skills_by_name[eng] = json.dumps(ls.get("skills") or [], ensure_ascii=False)
        from src.domains.runtime.engine.engine_select import merge_duplicate_engine_rows
        _rid_map = merge_duplicate_engine_rows(credential_id, c)
        for rt in body.runtimes or []:
            name = (rt.get("name") or "").strip().lower()
            if not name:
                continue
            _inst_raw = rt.get("installed")
            if _inst_raw is not None and str(_inst_raw).strip().lower() in ("false", "0"):
                _cap0 = rt.get("backend_capability") if isinstance(rt.get("backend_capability"), dict) else {}
                _cap0_status = str(_cap0.get("status") or "unavailable").strip().lower()
                _cap0_reason = str(_cap0.get("reason") or "backend CLI not found / engine not installed")
                _cap0_checked = str(_cap0.get("checked_at") or datetime.now(timezone.utc).isoformat())
                _row0 = c.execute(
                    "SELECT id FROM agent_runtimes WHERE credential_id=? AND lower(name)=? "
                    "ORDER BY id DESC LIMIT 1", (credential_id, name)).fetchone()
                if _row0:
                    _rid0 = _row0[0]
                    try:
                        from src.domains.runtime.engine import backend_health as _bh_reg
                        _bh_reg.observe_capability(c, _rid0, _cap0_status,
                                                   _cap0_reason, _cap0_checked)
                    except Exception as _bhe:
                        log.warning(f"register: capability observe failed for runtime={_rid0}: {_bhe}")
                    c.execute("UPDATE agent_runtimes SET installed=0, healthy=0, "
                              "backend_status=?, backend_reason=?, backend_checked_at=? "
                              "WHERE id=?", (_cap0_status, _cap0_reason, _cap0_checked, _rid0))
                else:
                    log.debug(
                        f"register: engine {name} not installed/unavailable "
                        f"(credential={credential_id}); no runtime row to mark")
                continue
            _ls_json = skills_by_name.get(name, "[]")
            _anchor = cloud_anchor_from_runtime_info(rt)
            _engine_uid = derive_engine_uid(_cred_uid, name, cred_scope, owner_id, "",
                                             engine_type=_anchor[0],
                                             provider_id=_anchor[1],
                                             template_id=_anchor[2],
                                             provider_uid=_anchor[3],
                                             template_uid=_anchor[4])
            _old_uid = ""
            try:
                c.execute("SELECT id, scope, owner_id, repo_key, org_id FROM agent_runtimes "
                          "WHERE engine_uid=? LIMIT 1", (_engine_uid,))
                row = c.fetchone()
            except Exception:
                row = None
            if row is None and any(_anchor):
                try:
                    _ou = c.execute("SELECT engine_uid FROM agent_runtimes "
                                    "WHERE credential_id=? AND lower(name)=? "
                                    "ORDER BY id DESC LIMIT 1",
                                    (credential_id, name)).fetchone()
                    _old_uid = (_ou[0] or "") if _ou else ""
                except Exception:
                    _old_uid = ""

            c.execute("SELECT id, scope, owner_id, repo_key, org_id, desired_plugins FROM agent_runtimes "
                      "WHERE credential_id=? AND lower(name)=? ORDER BY id DESC LIMIT 1",
                      (credential_id, name))
            row = c.fetchone()

            _role_tags_json = ""
            try:
                _rt = rt.get("role_tags") or []
                if isinstance(_rt, list) and _rt:
                    _role_tags_json = json.dumps([str(t).strip().lower() for t in _rt if str(t).strip()], ensure_ascii=False)
            except Exception:
                _role_tags_json = ""
            _model_name = str(rt.get("model") or "").strip()[:120]
            _ri_val = rt.get("runtime_info") or "{}"
            _ri_platform = (rt.get("provider") or "").strip() or _parse_ri_platform(_ri_val)
            _ri_type = (rt.get("runtime_type") or "").strip() or ("cloud" if _ri_platform else "local")
            if row:
                rid = row[0]
                _row_desired_json = row[5] or "[]"

                try:
                    apply_runtime_state(c, rid, "online", datetime.now(timezone.utc).isoformat())
                    _model_name = str(rt.get("model") or "").strip()[:120]
                    c.execute("UPDATE agent_runtimes SET version=?, healthy=?, installed=1, cli_path=?, local_skills=?, worker_version=?, engine_uid=?, credential_uid=?, runtime_info=?, provider=?, runtime_type=?"
                              + (", role_tags=?" if _role_tags_json else "")
                              + (", model_name=?, model_source='worker_report', model_reported_at=?" if _model_name else "")
                              + " WHERE id=?",
                              (rt.get("version", ""), _register_healthy_guard(c, rid, bool(rt.get("healthy", True))),
                               rt.get("cli_path", ""), _ls_json, body.cli_version,
                               _engine_uid, _cred_uid,
                               _ri_val if isinstance(_ri_val, str) and _ri_val.strip() else "{}",
                               _ri_platform, _ri_type)
                              + ((_role_tags_json,) if _role_tags_json else ())
                              + (( _model_name, datetime.now(timezone.utc).isoformat()) if _model_name else ())
                              + (rid,))
                except Exception:
                    apply_runtime_state(c, rid, "online", datetime.now(timezone.utc).isoformat())
                    _model_name = str(rt.get("model") or "").strip()[:120]
                    c.execute("UPDATE agent_runtimes SET version=?, healthy=?, installed=1, cli_path=?, local_skills=?, worker_version=?"
                              + (", role_tags=?" if _role_tags_json else "")
                              + (", model_name=?, model_source='worker_report', model_reported_at=?" if _model_name else "")
                              + " WHERE id=?",
                              (rt.get("version", ""), _register_healthy_guard(c, rid, bool(rt.get("healthy", True))),
                               rt.get("cli_path", ""), _ls_json, body.cli_version)
                              + ((_role_tags_json,) if _role_tags_json else ())
                              + (( _model_name, datetime.now(timezone.utc).isoformat()) if _model_name else ())
                              + (rid,))
                else:
                    if _old_uid and _old_uid != _engine_uid:
                        _rb = rebase_engine_uid_references(c, _old_uid, _engine_uid)
                        log.info("engine_change_event: " + json.dumps(
                            {"event": "engine_uid_anchor_rebased", "runtime_id": rid,
                             "engine": name, "old_engine_uid": _old_uid,
                             "new_engine_uid": _engine_uid, "report": _rb},
                            ensure_ascii=False))

                if ((row[1] or "") != cred_scope or (row[2] or "") != owner_id
                        or (row[3] or "") != (cred_repo_key or "")
                        or (row[4] or 0) != cred_org_id):
                    c.execute("UPDATE agent_runtimes SET scope=?, owner_id=?, repo_key=?, org_id=? WHERE id=?",
                              (cred_scope, owner_id, cred_repo_key, cred_org_id, rid))
                    _ev = {"event": "engine_scope_synced", "credential_id": credential_id,
                           "runtime_id": rid, "engine": name,
                           "old": {"scope": row[1] or "", "owner_id": row[2] or "",
                                   "repo_key": row[3] or "", "org_id": row[4] or 0},
                           "new": {"scope": cred_scope, "owner_id": owner_id,
                                   "repo_key": cred_repo_key, "org_id": cred_org_id}}
                    log.info("engine_change_event: " + json.dumps(_ev, ensure_ascii=False))

            else:
                try:
                    c.execute(
                        "INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`, version, healthy, installed, status, last_seen_at, cli_path, scope, owner_id, local_skills, repo_key, worker_version, org_id, role_tags, engine_uid, credential_uid, runtime_info, provider, runtime_type, model_name, model_source, model_reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (credential_id, name, rt.get("display_name", name), name, rt.get("version", ""),
                         1 if rt.get("healthy", True) else 0, 1, "online",
                         datetime.now(timezone.utc).isoformat(), rt.get("cli_path", ""), cred_scope, owner_id, _ls_json, cred_repo_key, body.cli_version, cred_org_id, _role_tags_json, _engine_uid, _cred_uid,
                         _ri_val if isinstance(_ri_val, str) and _ri_val.strip() else "{}",
                         _ri_platform, _ri_type,
                         _model_name, "worker_report" if _model_name else "",
                         datetime.now(timezone.utc).isoformat() if _model_name else ""))
                except Exception:
                    c.execute(
                        "INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`, version, healthy, installed, status, last_seen_at, cli_path, scope, owner_id, local_skills, repo_key, worker_version, org_id, role_tags, model_name, model_source, model_reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (credential_id, name, rt.get("display_name", name), name, rt.get("version", ""),
                         1 if rt.get("healthy", True) else 0, 1, "online",
                         datetime.now(timezone.utc).isoformat(), rt.get("cli_path", ""), cred_scope, owner_id, _ls_json, cred_repo_key, body.cli_version, cred_org_id, _role_tags_json,
                         _model_name, "worker_report" if _model_name else "",
                         datetime.now(timezone.utc).isoformat() if _model_name else ""))
                rid = c.lastrowid
                _row_desired_json = "[]"
            try:
                from src.domains.runtime.engine.sandbox_capacity import (
                    apply_cloud_max_concurrent as _apply_mc)
                _apply_mc(c, rid, _ri_type, _ri_val)
            except Exception as _mc_e:
                log.warning(f"register: derive max_concurrent failed for {name}: {_mc_e}")
            try:
                _cap = rt.get("backend_capability")
                if isinstance(_cap, dict) and _cap.get("status"):
                    from src.domains.runtime.engine import backend_health as _bh_reg2
                    _bh_reg2.observe_capability(
                        c, rid, str(_cap.get("status")), str(_cap.get("reason") or ""),
                        str(_cap.get("checked_at") or ""))
            except Exception as _cap_e:
                log.warning(f"register: backend capability apply failed for {name}: {_cap_e}")
            try:
                from src.domains.runtime.engine import provider_check as _pc_reg
                _pc_reg.apply_registration_state(
                    c, rid, name, rt.get("llm_provider") if isinstance(rt.get("llm_provider"), dict) else None)
            except Exception as _pc_e:
                log.warning(f"register: llm provider check failed for {name}: {_pc_e}")
            try:
                from src.domains.runtime.engine import model_alignment as _ma_reg
                _ma_reg.apply_registration_state(
                    c, rid, name,
                    rt.get("model_alignment") if isinstance(rt.get("model_alignment"), dict) else None)
            except Exception as _ma_e:
                log.warning(f"register: model alignment apply failed for {name}: {_ma_e}")
            try:
                c.execute(
                    "UPDATE agent_runtimes SET engine_type=?, provider_id=?, template_id=?, "
                    "provider_uid=?, template_uid=? WHERE id=?",
                    (_anchor[0] or "", _anchor[1] or "", _anchor[2] or "",
                     _anchor[3] or "", _anchor[4] or "", rid))
            except Exception:
                pass
            c.execute("SELECT ifnull(tags_user_set,0), ifnull(role_tags,'') FROM agent_runtimes WHERE id=?", (rid,))
            _ts_row = c.fetchone()
            _user_set = (_ts_row[0] if _ts_row else 0) or 0
            _declared_src = _role_tags_json or ((_ts_row[1] if _ts_row else "") or "")
            _declared: list = []
            try:
                _parsed = json.loads(_declared_src) if _declared_src else []
                if isinstance(_parsed, list):
                    _declared = [str(t).strip().lower() for t in _parsed if str(t).strip()]
            except Exception:
                _declared = []
            _seeded = seed_role_caps_from_declared(c, rid, _declared, _user_set)
            if not _seeded:
                try:
                    from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc
                    _ensure_rc(c, rid, declared=_declared, user_set=_user_set, source="register")
                except Exception as _erc:
                    log.warning(f"runtime_register: role caps ensure failed rid={rid}: {_erc}")
            try:
                c.execute(
                    "UPDATE engine_capabilities SET engine_uid=? WHERE runtime_id=? AND (engine_uid IS NULL OR engine_uid='')",
                    (_engine_uid, rid))
            except Exception:
                pass
            from src.domains.mgmt.routes.settings import _sync_agent_tags
            _sync_agent_tags(rid, c)
            try:
                from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags as _sdat
                _st_row = c.execute("SELECT scene_tags FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
                _et = ""
                try:
                    _et = (json.loads(rt.get("runtime_info") or "{}").get("engine_type") or "")
                except Exception:
                    _et = ""
                _sdat(c, rid, name, cred_scope, _st_row[0] if _st_row else "", engine_uid=_engine_uid,
                      engine_type=_et)
            except Exception as _at_e:
                log.warning(f"runtime_register: agent_tags derive failed for {rid}: {_at_e}")
            _desired_plugins: list[str] = []
            try:
                from src.domains.mgmt.plugins.resolver import desired_plugins_for_tags as _dpft
                _tags = []
                if isinstance(rt.get("role_tags"), list):
                    _tags = [str(t).strip().lower() for t in rt["role_tags"] if str(t).strip()]
                if not _tags:
                    _ec = c.execute(
                        "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,)).fetchall()
                    _tags = [r[0] for r in _ec if r and r[0]]
                _desired_plugins = _dpft(_tags)
            except Exception as _dp_err:
                log.warning(f"runtime_register: desired_plugins resolve failed: {_dp_err}")
            try:
                _console_desired = json.loads(_row_desired_json) if _row_desired_json else []
                if isinstance(_console_desired, list):
                    _desired_plugins = sorted(set(_desired_plugins) | {
                        str(n).strip() for n in _console_desired if str(n).strip()})
            except Exception:
                pass
            registered.append({"id": rid, "name": name,
                               "desired_plugins": _desired_plugins, "engine_uid": _engine_uid})
        db.commit()
    probe_url = ""
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        if _storage is not None:
            with db_lock:
                _c = db.cursor()
                _row = _c.execute(
                    "SELECT file_path FROM skill WHERE file_path != '' AND is_active=1 LIMIT 1").fetchone()
            if (_row and _row[0]):
                probe_url = _storage.temporary_url(_row[0], expires=int(os.environ.get("RUNTIME_PROBE_URL_TTL", "300")))
    except Exception:
        pass
    return {"runtimes": registered, "server_url": _server_url(), "probe_url": probe_url}


@router.post("/heartbeat")
async def runtime_heartbeat(body: HeartbeatBody, request: Request, credential_id: int = Depends(_require_credential)):
    """心跳入口（async 包装）。

    心跳必须走 async：uvicorn 把 sync 端点放进 anyio 线程池，而 messages 批量上报、
    recover-orphans 这类长请求会把 40 个槽位吃满，心跳只能排队到客户端 40s 超时 ——
    实测 116 侧连续三次 TimeoutError(40s) 之后突然 0.05s，正是池子被长请求占住的波形。
    真正的 DB 写入交给线程池，既不阻塞事件循环，也不占请求线程池的槽。
    """
    return await asyncio.to_thread(_heartbeat_impl, body, request, credential_id)


def _heartbeat_impl(body: HeartbeatBody, request: Request, credential_id: int):
    """更新 runtime 在线态 / last_seen_at。

    归属校验：只允许更新当前凭据名下的 runtime（credential_id 匹配），
    防止已吊销设备的旧 runtime id 被其它 active 凭据的心跳刷回 online
    （revoke 物理删除 agent_runtimes 行；无校验则吊销的设备行会被残留 agent 复活）。

    响应携带 cancelled_tasks 列表——worker 收到后立即杀引擎进程，
    实现任务取消实时感知（延迟 15 秒，覆盖 step 很长时 report_messages 410 不触发的场景）。
    """
    now = datetime.now(timezone.utc).isoformat()
    client_ip = _client_ip(request)
    cancelled_tasks = []
    with _runtime_cursor() as c:
        _set = ["last_seen_at=?", "last_ip=?"]
        _vals: list = [now, client_ip]
        _disk_reported = False
        for _col, _val in (("cpu_percent", body.cpu_percent),
                           ("memory_percent", body.memory_percent),
                           ("disk_percent", body.disk_percent),
                           ("disk_avail_bytes", body.disk_avail_bytes),
                           ("disk_total_bytes", body.disk_total_bytes),
                           ("disk_inode_avail", body.disk_inode_avail),
                           ("disk_inode_total", body.disk_inode_total),
                           ("tmp_percent", body.tmp_percent),
                           ("bandwidth_percent", body.bandwidth_percent),
                           ("bandwidth_mbps", body.bandwidth_mbps),
                           ("load_avg", body.load_avg)):
            if _val is not None:
                _set.append(f"{_col}=?")
                _vals.append(_val)
                if _col.startswith("disk_"):
                    _disk_reported = True
        if _disk_reported:
            _set.append("disk_reported_at=?")
            _vals.append(now)
        if body.spec:
            _set.append("spec=?")
            _vals.append(body.spec)
        for _acp_col, _acp_val in (("acp_state_db_bytes", body.acp_state_db_bytes),
                                   ("acp_state_db_cleanup_counts", body.acp_state_db_cleanup_counts),
                                   ("acp_state_db_bytes_freed_total", body.acp_state_db_bytes_freed_total),
                                   ("acp_resume_skipped_total", body.acp_resume_skipped_total)):
            _set.append(f"{_acp_col}=?")
            _vals.append(_acp_val)
        for _jan_col, _jan_val in (("tmp_janitor_removed_items_total",
                                    body.tmp_janitor_removed_items_total),
                                   ("tmp_janitor_removed_bytes_total",
                                    body.tmp_janitor_removed_bytes_total)):
            if _jan_val is not None:
                _set.append(f"{_jan_col}=?")
                _vals.append(_jan_val)
        for _ca_col, _ca_val in (("codearts_tasks_residual_dirs",
                                  body.codearts_tasks_residual_dirs),
                                 ("codearts_tasks_residual_bytes",
                                  body.codearts_tasks_residual_bytes)):
            if _ca_val is not None:
                _set.append(f"{_ca_col}=?")
                _vals.append(_ca_val)
        c.execute(f"UPDATE runtime_credentials SET {', '.join(_set)} WHERE id=?",
                  _vals + [credential_id])
        if body.runtime_ids:
            ph = ",".join("?" for _ in body.runtime_ids)
            c.execute(f"UPDATE agent_runtimes SET status='online', last_seen_at=? WHERE id IN ({ph}) AND credential_id=?",
                      [now] + body.runtime_ids + [credential_id])
            if body.probe_results:
                for _pname, _pdata in body.probe_results.items():
                    _pstatus = (_pdata.get("status") or "pending") if isinstance(_pdata, dict) else "pending"
                    _platency = (_pdata.get("latency") or 0) if isinstance(_pdata, dict) else 0
                    _plast = (_pdata.get("last_probe") or now) if isinstance(_pdata, dict) else now
                    _perror = (_pdata.get("error") or "") if isinstance(_pdata, dict) else ""
                    _prid_row = c.execute(
                        "SELECT id FROM agent_runtimes WHERE name=? AND credential_id=?",
                        (_pname, credential_id)).fetchone()
                    _prid = _prid_row[0] if _prid_row else 0
                    _existing_last = c.execute(
                        "SELECT probe_last FROM agent_runtimes WHERE name=? AND credential_id=?",
                        (_pname, credential_id)).fetchone()
                    _existing_last = (_existing_last[0] if _existing_last else "") or ""
                    if _plast and _plast == _existing_last:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, probe_error=? "
                            "WHERE name=? AND credential_id=?",
                            (_pstatus, _platency, _plast, _perror, _pname, credential_id)
                        )
                        continue
                    if _prid:
                        try:
                            _cap_status = str(_pdata.get("backend_status") or "").strip().lower()
                            _cap_reason = str(_pdata.get("backend_reason") or _perror or "")
                            if not _cap_status:
                                from src.domains.runtime.engine.backend_capability import (
                                    status_from_probe as _status_from_probe)
                                _cap_status = _status_from_probe(_pname, _pstatus, _perror)
                            if _cap_status:
                                from src.domains.runtime.engine import backend_health as _bh_hb
                                _bh_hb.observe_capability(c, _prid, _cap_status, _cap_reason, _plast)
                        except Exception as _cap_e:
                            log.warning(f"runtime heartbeat capability observe failed "
                                        f"(runtime={_prid}): {_cap_e}")
                    if _pstatus == "ok":
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, probe_error=?, "
                            "probe_fail_count=0, probe_spawn_fail_count=0, healthy=1 "
                            "WHERE name=? AND credential_id=?",
                            (_pstatus, _platency, _plast, _perror, _pname, credential_id)
                        )
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_ok(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe ok recovery hook failed (runtime={_prid}): {_rce}")
                    elif _pstatus in ("fail", "model_unreachable"):
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, probe_error=?, "
                            "probe_fail_count=probe_fail_count+1, probe_spawn_fail_count=0, "
                            "healthy=CASE WHEN probe_fail_count+1>=2 THEN 0 ELSE healthy END "
                            "WHERE name=? AND credential_id=?",
                            (_pstatus, _platency, _plast, _perror, _pname, credential_id)
                        )
                        if _pstatus == "model_unreachable":
                            log.warning(f"runtime probe model_unreachable: engine={_pname} "
                                        f"credential={credential_id} error={_perror[:200]}")
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_break(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe break hook failed (runtime={_prid}): {_rce}")
                    elif _pstatus == "spawn_failed":
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, probe_error=?, "
                            "probe_spawn_fail_count=probe_spawn_fail_count+1, "
                            "healthy=CASE WHEN probe_spawn_fail_count+1>=? THEN 0 ELSE healthy END "
                            "WHERE name=? AND credential_id=?",
                            (_pstatus, _platency, _plast, _perror, _PROBE_SPAWN_FAIL_TRIP,
                             _pname, credential_id)
                        )
                        _sf = c.execute(
                            "SELECT probe_spawn_fail_count FROM agent_runtimes WHERE name=? AND credential_id=?",
                            (_pname, credential_id)).fetchone()
                        _sf_count = (_sf[0] or 0) if _sf else 0
                        if _sf_count >= _PROBE_SPAWN_FAIL_TRIP:
                            _sf_hint = (
                                f" | spawn_failed x{_sf_count}: persistent resource exhaustion "
                                "(EMFILE/ENOMEM/EAGAIN); fix: raise fd limit (LimitNOFILE=524288 / ulimit -n), "
                                "free memory, restart worker; engine re-enabled automatically on next ok probe")
                            c.execute(
                                "UPDATE agent_runtimes SET probe_error=?, healthy=0 "
                                "WHERE name=? AND credential_id=?",
                                (_perror + _sf_hint, _pname, credential_id)
                            )
                        log.warning(f"runtime probe spawn_failed (not counted as consecutive failure, "
                                    f"spawn_fail_count={_sf_count}/{_PROBE_SPAWN_FAIL_TRIP}): "
                                    f"engine={_pname} credential={credential_id} error={_perror[:200]}")
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_spawn_failed(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime spawn_failed window hook failed (runtime={_prid}): {_rce}")
                    else:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, probe_error=? "
                            "WHERE name=? AND credential_id=?",
                            (_pstatus, _platency, _plast, _perror, _pname, credential_id)
                        )
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_break(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe break hook failed (runtime={_prid}): {_rce}")
            ph2 = ",".join("?" for _ in body.runtime_ids)
            rows = c.execute(
                f"SELECT id FROM agent_tasks WHERE runtime_id IN ({ph2}) AND status='cancelled'",
                body.runtime_ids
            ).fetchall()
            cancelled_tasks = [r[0] for r in rows]

            try:
                for _rid in body.runtime_ids:
                    c.execute(
                        "SELECT COUNT(*) FROM agent_tasks "
                        "WHERE runtime_id=? AND status IN ('dispatched','running')",
                        (_rid,))
                    _actual = c.fetchone()[0] or 0
                    c.execute("SELECT busy_slots FROM agent_runtimes WHERE id=?", (_rid,))
                    _busy = c.fetchone()[0] or 0
                    if _busy != _actual:
                        log.info(f"heartbeat busy_slots reconcile: runtime={_rid} "
                                 f"busy={_busy} actual={_actual} -> reset")
                        c.execute("UPDATE agent_runtimes SET busy_slots=? WHERE id=?",
                                  (_actual, _rid))
            except Exception as _bre:
                log.warning(f"heartbeat busy_slots reconcile failed: {_bre}")
            try:
                from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags as _sdat_hb
                for _rid in body.runtime_ids:
                    _hb_row = c.execute(
                        "SELECT r.name, r.scene_tags, r.engine_uid, COALESCE(rc.scope,'global'), r.runtime_info, "
                        "ifnull(r.role_tags,''), ifnull(r.tags_user_set,0) "
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.id=? AND r.credential_id=?", (_rid, credential_id)).fetchone()
                    if _hb_row:
                        _et_hb = ""
                        try:
                            _et_hb = (json.loads(_hb_row[4] or "{}").get("engine_type") or "")
                        except Exception:
                            _et_hb = ""
                        _user_set_hb = _hb_row[6] or 0
                        try:
                            _p_decl = json.loads(_hb_row[5] or "[]")
                            if not isinstance(_p_decl, list):
                                _p_decl = []
                        except Exception:
                            _p_decl = []
                        try:
                            _seeded = (seed_role_caps_from_declared(c, _rid, _p_decl, _user_set_hb)
                                       if _p_decl else [])
                            if not _seeded:
                                from src.domains.runtime.engine.role_caps import ensure_role_caps as _ensure_rc_hb
                                _ensure_rc_hb(c, _rid, declared=_p_decl, user_set=_user_set_hb,
                                              source="heartbeat")
                        except Exception as _sde:
                            log.warning(f"heartbeat role caps ensure failed (runtime={_rid}): {_sde}")
                        _sdat_hb(c, _rid, _hb_row[0], _hb_row[3], _hb_row[1], engine_uid=_hb_row[2] or "",
                                 engine_type=_et_hb)
            except Exception as _at_e:
                log.warning(f"heartbeat agent_tags derive failed: {_at_e}")
        try:
            c.connection.commit()
        except Exception:
            db.commit()

    if body.log_lines:
        import os as _os, json as _json
        from src.kernel.config import LOG_DIR
        _worker_log_dir = _os.path.join(LOG_DIR, "workers")
        _os.makedirs(_worker_log_dir, exist_ok=True)
        _wname = ""
        try:
            with db_lock:
                c2 = db.cursor()
                c2.execute("SELECT name, device_name FROM runtime_credentials WHERE id=?", (credential_id,))
                row = c2.fetchone()
                if row:
                    _wname = row[1] or row[0] or f"worker-{credential_id}"
        except Exception:
            _wname = f"worker-{credential_id}"
        _wf = _os.path.join(_worker_log_dir, f"{credential_id}.log")
        with open(_wf, "a", encoding="utf-8") as _wf_fp:
            for ll in body.log_lines:
                _entry = {
                    "ts": ll.ts or now,
                    "level": ll.level,
                    "component": "worker",
                    "request_id": "-",
                    "message": ll.message,
                    "worker_id": credential_id,
                    "worker_name": _wname,
                }
                _wf_fp.write(_json.dumps(_entry, ensure_ascii=False) + "\n")
        try:
            from src.domains.insight import public as _obs_public
            _recs = [{"ts": (ll.ts or now), "level": ll.level, "component": "worker",
                      "msg": ll.message, "source": _wname or f"worker-{credential_id}",
                      "runtime_id": 0} for ll in body.log_lines]
            _obs_public.ingest_logs(_recs, default_source=_wname or f"worker-{credential_id}")
        except Exception as _ole:
            log.warning(f"obs_log worker ingest failed: {_ole}")

    from src.kernel.worker_package import worker_code_version
    _latest_ver = worker_code_version()

    return {"status": "ok", "cancelled_tasks": cancelled_tasks, "latest_version": _latest_ver}


@router.get("/admin/event-bus", operation_id="runtime_event_bus", summary="Event bus debug")
def event_bus_debug(user: dict = Depends(require_no_session_token)):
    """Debug endpoint: show event bus history and listeners."""
    from src.api.event_bus import get_event_bus
    bus = get_event_bus()
    return {
        "history": bus.get_history(),
        "listeners": {k: len(v) for k, v in bus._listeners.items()},
        "total_events": len(bus.get_history()),
    }



@router.get("/admin/machine-health", operation_id="runtime_machine_health", summary="Machine health overview", description="Machine health overview for all engines: {runtime_id, name, health_score, total_tasks, failed_tasks, consecutive_failures, failure_rate, health_abnormal, health_reason, last_failure_at, ...}. Issue #498: health_abnormal/health_reason expose the unified abnormality verdict (heartbeat_lost > consecutive_failures > low_score) with small-sample exemption and failure decay self-heal.")
def machine_health_overview(user: dict = Depends(require_no_session_token)):
    """获取所有引擎的机器健康度概览（供前端/运维查看）。

    返回 [{runtime_id, name, health_score, total_tasks, failed_tasks,
           consecutive_failures, failure_rate, health_abnormal,
           health_reason, last_failure_at, ...}]
    """
    from src.domains.runtime.engine.health_scorer import get_all_health_scores
    from src.domains.runtime.engine.instances import runtime_instance_name
    scores = get_all_health_scores()
    for s in scores:
        s["engine_name"] = runtime_instance_name(s.get("runtime_id", 0))
    return {"engines": scores}


@router.get("/admin/machine-health/{runtime_id}", operation_id="runtime_machine_health_detail", summary="Single runtime health detail", description="Health detail for a single engine. Issue #498: includes health_abnormal/health_reason (unified verdict), failed_tasks_effective (decayed-window failures) and last_failure_at for self-heal observability.")
def machine_health_detail(runtime_id: int, user: dict = Depends(require_no_session_token)):
    """获取单个引擎的健康度详情。

    Issue #1104（契约 AT-RNT-52）：详情语义——不存在的 runtime_id 返回 404
    （统一错误结构），不再回退 get_health_score 现算通路返回 200 全量结构。
    """
    with _domain_cursor("runtime") as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "runtime not found"})
    from src.domains.runtime.engine.health_scorer import get_health_score
    from src.domains.runtime.engine.instances import runtime_instance_name
    data = get_health_score(runtime_id, force_refresh=True)
    data["engine_name"] = runtime_instance_name(runtime_id)
    return data


@router.post("/admin/batch-recover", operation_id="runtime_batch_recover", summary="Batch recover stale tasks")
def batch_recover_stale_tasks_api(user: dict = Depends(require_no_session_token)):
    """Manually trigger batch stale task recovery (Phase 5)."""
    from src.domains.runtime.engine.service import batch_recover_stale_tasks
    result = batch_recover_stale_tasks()
    return result


class RuntimeClaimBody(BaseModel):
    """v3.0：worker 能力动态声明（零落库）——claim 每次携带"""
    supports_obs_url: bool = False
    prefer_fallback: bool = False
    expected_task_id: str = ""
    expected_event_seq: int = 0
    allow_queue: bool = False

    @model_validator(mode="after")
    def _expected_pair(self):
        if bool(self.expected_task_id) != bool(self.expected_event_seq):
            raise ValueError(
                "expected_task_id and expected_event_seq must be provided together")
        return self


def _require_runtime_admin(runtime_id: int, user: dict) -> None:
    """扫雷⑨-H3：用户通道（JWT/API Key）写引擎配置的归属校验。

    - session_token / api_key：作用域已限定，与 check_repo_access 同口径豁免；
    - scope=user：仅 owner 本人（agent_runtimes.owner_id == 用户 id，Issue #654 口径）；
    - scope=repo：仓库托管人（check_repo_access → managed_repos 归属）；
    - scope=global：平台级共享引擎，维持现状放行（历史行为，不收窄）。
    [rebase 并入 2026-11-12] 基线 post-fork 新增（62568298e）。
    """
    auth_type = user.get("auth_type", "jwt")
    if is_worker_or_api_key(user):
        return
    with _runtime_cursor() as c:
        c.execute("SELECT scope, owner_id, repo_key FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    scope, owner_id, repo_key = row[0] or "global", row[1] or "", row[2] or ""
    if scope == "user":
        if owner_id and owner_id == str(user.get("id") or ""):
            return
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅引擎 owner 可修改该引擎配置"})
    if scope == "repo":
        try:
            from src.api.deps import check_repo_access
            check_repo_access(user, repo_key)
            return
        except Exception:
            pass
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅仓库托管人可修改该引擎配置"})


def _require_runtime_owned(runtime_id: int, credential_id: int) -> None:
    """Issue #520：校验 runtime 归属当前 rta_ 凭据（agent_runtimes.credential_id）。

    他人 runtime_id → 403（fail-closed，不泄露任务信息）。
    """
    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=? AND credential_id=?",
                  (runtime_id, credential_id))
        if not c.fetchone():
            raise HTTPException(status_code=403, detail={
                "code": 403, "message": "runtime not owned by this credential"})


def _task_skill_allow_user(task: dict) -> bool:
    """任务持久化的按名解析口径（Issue #4040）；缺列/历史任务 → True。"""
    from src.domains.runtime.engine.service import task_skill_allow_user
    return task_skill_allow_user(task)


def _resolve_task_skill_object_key(task: dict) -> str:
    """按任务口径解析技能 OBS 对象键（skill_id 权威 → 名字降级）。

    Issue #4040：名字降级必须沿用入队时落库的 ``skill_allow_user``——场景/自动化
    任务为 False（只认 repo→official），避免 claim 物化重新命中同名个人技能并
    生成其 skill_key。显式 ``skill_id`` 仍是权威绑定，不受该口径影响。
    """
    skill = (task.get("skill") or "").strip()
    if not skill:
        return ""
    from src.domains.mgmt.public import resolve_skill_id, get_skill_object_key, get_skill_by_id
    _allow_user = _task_skill_allow_user(task)
    _skill_id = task.get("skill_id") or 0
    _task_repo = task.get("repo_key") or ""
    _task_uid = task.get("user_id") or ""
    if _skill_id:
        _sk = get_skill_by_id(_skill_id)
        if _sk:
            return _sk.get("file_path") or ""
        _sid = resolve_skill_id(skill, repo_key=_task_repo, user_id=_task_uid,
                                allow_user=_allow_user)
        return get_skill_object_key(_sid) if _sid else ""
    _sid = resolve_skill_id(skill, repo_key=_task_repo, user_id=_task_uid,
                            allow_user=_allow_user)
    return get_skill_object_key(_sid) if _sid else ""


def _attach_skill_obs(task: dict) -> None:
    """v3.0：任务附 OBS 直连信息（claim 现签 URL——file_path 权威、永远最新）。

    skill_obs_url：预签名 URL（TTL env RUNTIME_SKILL_URL_TTL，默认 1800s）
    skill_key：对象键（worker 侧可记录/排查用）
    mode：obs（直连）/ ""（无 OBS——worker 走 skill_files）
    """
    try:
        from src.domains.runtime.storage import get_storage
        _storage = get_storage()
        if _storage is None:
            return
        skill = (task.get("skill") or "").strip()
        if not skill:
            return
        _okey = _resolve_task_skill_object_key(task)
        if not _okey:
            try:
                from src.domains.mgmt.public import resolve_official_checker_skill
                _fb = resolve_official_checker_skill(task.get("agent_type") or "")
                if _fb and _fb.get("file_path"):
                    _okey = _fb.get("file_path")
                    task["skill_fallback"] = {
                        "skill_name": _fb.get("skill_name"),
                        "skill_id": _fb.get("id") or 0,
                    }
                    log.info(f"claim skill fallback: '{skill}' not found, agent_type="
                             f"{task.get('agent_type')} -> official checker "
                             f"'{_fb.get('skill_name')}' (id={_fb.get('id')})")
            except Exception as _fb_e:
                log.warning(f"claim skill fallback resolve failed: {_fb_e}")
        if not _okey:
            return
        ttl = int(os.environ.get("RUNTIME_SKILL_URL_TTL", "1800"))
        task["skill_key"] = _okey
        task["skill_obs_url"] = _storage.temporary_url(_okey, expires=ttl)
        task["mode"] = "obs"
    except Exception as e:
        log.warning(f"attach skill_obs failed: {e}")


def _attach_skill_scope_meta(task: dict) -> None:
    """Issue #6209：把仓内技能 scope/归属/注册路径随 claim 载荷下发。

    worker 侧 ``get_skill_by_id`` 依赖服务端 mgmt DB，远程 worker 空库解析失败 →
    任务书仓内基线比对因 scope 未知而不启用（fail-open）。服务端在 claim 时已持库，
    解析后写入 task 载荷，worker 以载荷兜底，确保该比对不被静默跳过。
    """
    try:
        if not (task.get("skill") or "").strip():
            return
        _sid = int(task.get("skill_id") or 0)
        if not _sid:
            return
        from src.domains.mgmt.public import get_skill_by_id
        _sk = get_skill_by_id(_sid) or {}
        if _sk.get("scope"):
            task["skill_scope"] = _sk.get("scope") or ""
        if _sk.get("owner_id"):
            task["skill_owner"] = _sk.get("owner_id") or ""
        if _sk.get("skill_path"):
            task["skill_path"] = _sk.get("skill_path") or ""
    except Exception as e:
        log.warning(f"attach skill scope meta failed: {e}")


def _request_base_url(request) -> str:
    """按 worker 实际访问到的地址派生回连基址（不写死任何 IP）。

    worker 能看到我们用哪个 Host，反过来我们也可以用它——claim 请求本身就是
    "worker 能到达的地址"的实证。反向代理场景取 X-Forwarded-Proto，缺省 http。
    """
    if request is None:
        return ""
    try:
        host = (request.headers.get("host") or "").strip()
        if not host:
            return ""
        proto = (request.headers.get("x-forwarded-proto") or "").strip()
        if not proto:
            try:
                proto = request.url.scheme or "http"
            except Exception:
                proto = "http"
        proto = proto.split(",")[0].strip() or "http"
        return f"{proto}://{host}"
    except Exception:
        return ""


@router.post("/runtimes/{runtime_id}/tasks/claim")
def runtime_claim(runtime_id: int, request: Request, body: RuntimeClaimBody | None = None,
                        credential_id: int = Depends(_require_credential)):
    """按 runtime_id 拉取队首任务或 null（确定路由 D3 + 串行槽 D9）。

    v3.0：能力声明（supports_obs_url/prefer_fallback）动态携带；
    任务附 skill_obs_url（claim 现签预签名 URL）——prefer_fallback
    worker 直接给 mode=server-fetch（跳过 URL 直连尝试）。

    Issue #520：body 成对携带 expected_task_id/expected_event_seq 时透传服务层，
    在 db_lock 临界区内原子校验目标身份（未命中返回无任务，不回退 FIFO）；
    未提供 expected 保持原 FIFO 路径零改动（旧客户端零影响）。
    """
    task = service.claim(
        runtime_id,
        expected_task_id=(body.expected_task_id or None) if body else None,
        expected_event_seq=(body.expected_event_seq or None) if body else None,
    )
    scan_request = False
    if not task:
        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT pending_skill_scan FROM agent_runtimes WHERE id=? AND credential_id=?",
                          (runtime_id, credential_id))
                _row = c.fetchone()
                if _row and _row[0]:
                    scan_request = True
        except Exception:
            pass
    if task:
        _base = _request_base_url(request)
        if _base:
            _prev = str(task.get("server_url") or "")
            if _prev and _prev != _base:
                log.info(f"claim: server_url 按 worker 实际访问地址回填 {_prev} -> {_base}")
            task["server_url"] = _base
        _attach_skill_scope_meta(task)
        if body and body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}


@router.get("/runtimes/{runtime_id}/tags")
async def runtime_get_tags(runtime_id: int, credential_id: int = Depends(_require_credential)):
    """claim 前必经的标签查询：同样不能占 anyio 线程池槽（否则被长请求挤到超时）。"""
    return await asyncio.to_thread(_get_tags_impl, runtime_id, credential_id)


def _get_tags_impl(runtime_id: int, credential_id: int):
    """Return this engine's claimable tags from DB (worker polls this instead of ENGINE_TAGS env).

    Tags are managed by users via the console (settings.py CRUD endpoints).
    Workers call this endpoint to get their current tag list, enabling real-time
    tag updates without restart.
    """
    from src.kernel import db_registry as _dbreg
    tags = []
    try:
        with _dbreg.cursor("runtime") as c:
            c.execute(
                "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                "AND tag NOT LIKE '%:%' ORDER BY tag",
                (runtime_id,)
            )
            tags = [r[0] for r in c.fetchall()]
    except RuntimeError:
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            try:
                c.execute(
                    "SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1 "
                    "AND tag NOT LIKE '%:%' ORDER BY tag",
                    (runtime_id,)
                )
                tags = [r[0] for r in c.fetchall()]
            except Exception:
                tags = []
    except Exception:
        tags = []
    return {"tags": tags}



ENV_ASSEMBLY_DB_LOCK = "ENV_ASSEMBLY_DB_LOCK"
ENV_ASSEMBLY_INTERNAL = "ENV_ASSEMBLY_INTERNAL"
LLM_CRED_MISSING = "LLM_CRED_MISSING"

_LLM_STAGE_ALIAS = {
    "runtime_engine_lookup": "runtime_lookup",
    "provider_scope_resolve": "scope_route",
    "select_llm_cred": "cred_select",
}

_ENV_ASSEMBLY_DB_LOCK_MARKERS = (
    "database is locked", "database table is locked", "lock wait timeout",
)


def _classify_env_assembly_exc(exc) -> str:
    """env 组装异常 → error_code。db lock 家族 → DB_LOCK，其余 → INTERNAL。"""
    text = str(exc or "").lower()
    if any(marker in text for marker in _ENV_ASSEMBLY_DB_LOCK_MARKERS):
        return ENV_ASSEMBLY_DB_LOCK
    return ENV_ASSEMBLY_INTERNAL


def _record_env_assembly_failure(task_id: str, stage: str, exc, error_code: str):
    """Issue #4767 AC1：组装失败结构化记录（task_id/异常类名/子阶段/错误码）。

    log.error 供进程日志检索；report_messages 落 task_messages + agent_logs
    （`grape events detail` / obs 日志可按 task_id 关联）。记录失败不阻断返回。
    """
    _msg = (f"env assembly failed: task_id={task_id} stage={stage} "
            f"error_type={type(exc).__name__} error_code={error_code}: {exc}")
    log.error(f"task_env: env assembly failed: task_id={task_id} stage={stage} "
              f"error_type={type(exc).__name__} error_code={error_code}: {exc}")
    try:
        service.report_messages(task_id, [{"type": "error", "data": _msg}])
    except Exception as _re:  # noqa: BLE001 - 记录失败不阻断返回语义
        log.warning(f"task_env: env assembly failure record drop task_id={task_id}: {_re}")


def _assemble_llm_credentials(env: dict, task_id: str, user_id, task_repo_key: str):
    """LLM 凭据注入段（Issue #4767 从 runtime_task_env 拆出）。

    返回语义：
    - None：注入成功（env 原地更新 `_LLM_*`）；
    - 真缺凭据 payload：llm_cred_missing=True + source=user/repo + 指引
      （spec A 文案不变，新增 error_code=LLM_CRED_MISSING 供 worker 终态回填）；
    - 组装异常 payload：llm_cred_missing=True + source=env_error + env_error=True
      + error_code=ENV_ASSEMBLY_*；DB_LOCK 类先做一次短退避重试（就地消化瞬态
      故障），INTERNAL 不重试（保留完整异常类名可诊断，快速失败）。
    """
    import time as _time
    _backoff = max(0.0, float(os.environ.get("GRAPE_ENV_ASSEMBLY_RETRY_BACKOFF_SECONDS", "1.5")))
    _attempt = 0
    while True:
        _stage = "runtime_engine_lookup"
        try:
            engine_type = ""
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT r.runtime_info FROM agent_tasks t "
                    "LEFT JOIN agent_runtimes r ON t.runtime_id=r.id "
                    "WHERE t.id=?",
                    (task_id,),
                )
                _ri_row = c.fetchone()
            if _ri_row and _ri_row[0]:
                try:
                    _ri = json.loads(_ri_row[0])
                    engine_type = _ri.get("engine_type", "") or ""
                except Exception:
                    pass

            _stage = "provider_scope_resolve"
            _llm_mode, _llm_repo_key = "user", ""
            try:
                with db_lock:
                    c = db.cursor()
                    c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
                    _t_row = c.fetchone()
                    _prov_id = ""
                    if _t_row and _t_row[0]:
                        c.execute("SELECT runtime_info FROM agent_runtimes WHERE id=?", (_t_row[0],))
                        _r_row = c.fetchone()
                        if _r_row and _r_row[0]:
                            try:
                                _prov_id = str(json.loads(_r_row[0]).get("provider_id") or "")
                            except (ValueError, TypeError):
                                _prov_id = ""
                    _scope_row = None
                    if _prov_id:
                        from src.domains.mgmt import public as _mg_prov
                        _cred_id = _mg_prov.sandbox_provider_credential_id(_prov_id)
                        if _cred_id:
                            c.execute("SELECT scope, repo_key FROM runtime_credentials WHERE id=?",
                                      (_cred_id,))
                            _scope_row = c.fetchone()
            except Exception:
                pass
            if _scope_row and (_scope_row[0] in ("global", "repo")):
                _llm_mode = "repo"
                _llm_repo_key = task_repo_key or (_scope_row[1] or "")

            _stage = "select_llm_cred"
            from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred
            with db_lock:
                c = db.cursor()
                _llm_row = select_llm_cred(c, user_id, engine_type, mode=_llm_mode, repo_key=_llm_repo_key)
            if _llm_row:
                env["_LLM_PROVIDER"], env["_LLM_API_KEY"], env["_LLM_BASE_URL"], env["_LLM_MODEL"] = _llm_row
                return None
            _src_zh = "仓库设置" if _llm_mode == "repo" else "用户设置"
            return {"llm_cred_missing": True, "llm_cred_source": _llm_mode,
                    "error_code": LLM_CRED_MISSING,
                    "llm_cred_hint": f"缺少 LLM 凭据：该任务使用{'仓库级' if _llm_mode == 'repo' else '个人级'}沙箱平台，"
                                     f"请在【{_src_zh} → LLM 凭据】为引擎 {engine_type or 'common'} 配置后重试"}
        except Exception as _e:
            _code = _classify_env_assembly_exc(_e)
            _record_env_assembly_failure(task_id, _stage, _e, _code)
            if _code == ENV_ASSEMBLY_DB_LOCK and _attempt == 0:
                _attempt += 1
                log.info(f"task_env: env assembly db lock retry task_id={task_id} "
                         f"attempt={_attempt} backoff={_backoff}s")
                _time.sleep(_backoff)
                continue
            from src.domains.runtime.engine.dependency_check import LLMCredentialInjectionError
            _inj = LLMCredentialInjectionError(task_id=task_id,
                                              stage=_LLM_STAGE_ALIAS.get(_stage, _stage),
                                              source="env_error", cause=type(_e).__name__)
            log.warning(_inj.log_line())
            return {"llm_cred_missing": True, "llm_cred_source": "env_error",
                    "env_error": True, "error_code": _code,
                    "env_assembly_stage": _stage,
                    "llm_cred_stage": _inj.stage, "llm_cred_cause": _inj.cause,
                    "llm_cred_hint": "任务环境准备失败（LLM 凭据注入阶段），请查看平台日志后重试"}


@router.get("/tasks/{task_id}/env")
def runtime_task_env(task_id: str, credential_id: int = Depends(_require_credential)):
    """Return latest env (AK/SK + credentials) for a task from DB.

    Workers call this before executing to get fresh credentials,
    instead of relying on the env_extra snapshot from task creation time.

    [沙箱迁移 i7 漏移植恢复 2026-11-11] cloud_worker: 返回 LLM 凭据（B 机器无 DB，
    不能调 get_llm_credentials）——按 engine_type 两级查询: 引擎专属 → 通用兜底；
    按 Provider 凭据 scope 路由来源（global/repo → 仓库 LLM 凭据，user → 用户 LLM 凭据）。
    取不到返回 llm_cred_missing 让 worker 不建箱、任务 fail 带指引（spec A）。

    [Issue #4422 A 档止血] env 组装前强制归属校验（ensure_task_access）：
    跨账号/跨 runtime 读取 → 404（与任务不存在同形），拒绝路径不查询/组装
    任何 env，密钥不进进程内存。
    """
    ensure_task_access(task_id, credential_id)
    import json as _json
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine.service import _collect_server_env
    with db_lock:
        c = db.cursor()
        c.execute("SELECT user_id, account, repo_key FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="not found")
    user_id, account, task_repo_key = row[0] or 0, row[1] or "", row[2] or ""
    env = _collect_server_env(user_id, account)
    _task_runtime_id = 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
            _r = c.fetchone()
            _task_runtime_id = (_r[0] or 0) if _r else 0
    except Exception:
        pass
    try:
        from src.kernel.prompt_builder import resolve_task_server_env
        env.update(resolve_task_server_env(_task_runtime_id))
    except Exception as _base_e:
        log.warning(f"runtime_task_env service base resolve failed for task={task_id}: {_base_e}")
    from src.domains.runtime.engine.service import sync_task_session_token
    session_token = sync_task_session_token(task_id)
    if session_token:
        env["GRAPE_SESSION_TOKEN"] = session_token
    try:
        from src.domains.runtime.pipeline.event_pipeline import reconcile_task_scene_env
        reconcile_task_scene_env(task_id, env)
    except Exception as _scene_e:
        log.warning(f"runtime_task_env scene reconcile failed for task={task_id}: {_scene_e}")

    _llm_payload = _assemble_llm_credentials(env, task_id, user_id, task_repo_key)
    if _llm_payload is not None:
        return {"env": env, **_llm_payload}
    return {"env": env}


def _load_autopilot_custom_fields(task_id: str, issue_id: str = "") -> tuple[list, bool]:
    """Issue #5456：按任务来源反查 autopilot 任务已配置的 custom_fields。

    返回 `(fields, degraded)`：
    - 来源判定优先用 `issue_id`：autopilot 合成 issue 键 `autopilot-<字母>` 直接
      编码巡检任务 id（`autopilot_task_id_from_issue_ref`），不依赖
      `autopilot_executions.agent_task_id` 是否已回写（direct 历史断点）；
    - 非合成键时回退 `autopilot_executions.agent_task_id` 权威关联；
    - 读取异常 → `degraded=True` 且 fields 为空，调用方必须标注原因未知，不得
      把「读不到」等同于「未配置」。
    """
    try:
        from src.kernel.issue_ident import autopilot_task_id_from_issue_ref
        task_ref = autopilot_task_id_from_issue_ref(issue_id) if issue_id else 0
        if not task_ref:
            with _dbreg.read_cursor_for("runtime") as c:
                c.execute(
                    "SELECT task_id FROM autopilot_executions WHERE agent_task_id=? "
                    "ORDER BY id DESC LIMIT 1", (task_id,))
                row = c.fetchone()
            if not row or not row[0]:
                return [], False
            try:
                task_ref = int(row[0])
            except (TypeError, ValueError):
                return [], False
        from src.domains.mgmt import public as _mgmt_public
        raw = _mgmt_public.autopilot_task_custom_fields_any(task_ref)
        if raw is None:
            return [], False
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else raw
        return (parsed if isinstance(parsed, list) else []), False
    except Exception as e:  # noqa: BLE001 - 只读自查按「配置未知」降级，但留日志
        log.warning(f"env-audit: load autopilot custom_fields failed task={task_id}: {e}")
        return [], True


@router.get("/tasks/{task_id}/env-audit", operation_id="runtime_task_env_audit",
            summary="Read-only custom_fields injection audit for a task",
            description="Issue #5456: field-level, read-only self-check of scene/autopilot custom_fields env injection. Returns per-field name/status/reason_code only (never values): not configured vs configured-but-injection-lost. `fields` is required (comma/space separated variable names).")
def runtime_task_env_audit(task_id: str,
                           fields: str = Query(..., description="逗号/空格分隔的待审计变量名（必填）"),
                           credential_id: int = Depends(_require_credential)):
    """worker 只读自查：判断 custom_fields（场景或 autopilot，含 is_secret）是否注入本任务。

    与注入链路同源读取：任务 env_extra（解密后）+ 场景 advanced_options.custom_fields
    +（无场景时）autopilot 任务 custom_fields。仅审计显式传入的字段，输出
    字段名/状态/原因码，**不含字段值**；密文与非密同构脱敏。
    """
    ensure_task_access(task_id, credential_id)
    requested = [x.strip() for x in str(fields or "").replace(",", " ").split() if x.strip()]
    if not requested:
        raise HTTPException(status_code=400,
                            detail={"code": 400, "message": "fields 不能为空，请显式传入待审计变量名"})
    return _audit_task_custom_fields(task_id, requested, credential_id)


def _audit_task_custom_fields(task_id: str, requested, credential_id: int) -> dict:
    """字段级注入审计单一实现（端点显式字段 / 终态诊断全量字段共用）。

    `requested` 为 None 时审计当前来源下全部已配置字段（仅用于服务端失败诊断，
    不对外暴露字段全集）。
    """
    with _dbreg.read_cursor_for("runtime") as c:
        row = c.execute(
            "SELECT repo_key, issue_id, agent_type, env_extra FROM agent_tasks WHERE id=?",
            (task_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    repo_key, issue_id, agent_type, env_raw = (
        row[0] or "", row[1] or "", row[2] or "", row[3])
    from src.domains.runtime.engine.env_extra_security import (
        ENV_EXTRA_NOT_CONFIGURED,
        decrypt_env_extra_with_status,
    )
    env, env_status = decrypt_env_extra_with_status(
        env_raw, task_id=task_id, plaintext_policy="report",
        credential_id=credential_id)
    env_unreadable = bool(env_status) and env_status != ENV_EXTRA_NOT_CONFIGURED
    from src.kernel.issue_ident import is_autopilot_issue_ref
    from src.kernel.scene_custom_env import (
        FIELD_STATUS_INJECTED,
        FIELD_STATUS_INJECTED_EMPTY,
        FIELD_STATUS_INJECTION_LOST,
        FIELD_STATUS_NOT_CONFIGURED,
        FIELD_STATUS_REJECTED,
        FIELD_STATUS_SCOPE_EXCLUDED,
        FIELD_STATUS_UNKNOWN,
        FIELD_STATUS_REASON_AUDIT_UNAVAILABLE,
        audit_custom_field_injection,
        rejected_field_names,
        scope_excluded_field_names,
    )
    is_autopilot = is_autopilot_issue_ref(issue_id)
    degraded_reasons: list = []
    if env_unreadable:
        log.warning(f"env-audit: decrypt env_extra failed task={task_id} status={env_status}")
        degraded_reasons.append("env_decrypt_unavailable")
    scene_id = ""
    scene_fields: list = []
    if not is_autopilot:
        scene_id = str(env.get("GRAPE_SCENE_ID") or "").strip()
        if not scene_id:
            try:
                from src.api.session_store import resolve_scene_id
                scene_id = resolve_scene_id(repo_key, issue_id) or ""
            except Exception as e:  # noqa: BLE001 - 场景解析失败按未知降级，但留日志
                log.warning(f"env-audit: resolve scene failed task={task_id} repo={repo_key}: {e}")
                degraded_reasons.append("scene_resolve_unavailable")
        if scene_id:
            try:
                from src.api.session_store import get_scene_advanced_options
                options = get_scene_advanced_options(repo_key, scene_id) or {}
                scene_fields = options.get("custom_fields", []) or []
            except Exception as e:  # noqa: BLE001 - 场景配置读取失败按未知降级，但留日志
                log.warning(f"env-audit: load scene custom_fields failed task={task_id} "
                            f"scene={scene_id}: {e}")
                degraded_reasons.append("scene_config_unavailable")
    autopilot_fields: list = []
    if is_autopilot or not scene_id or not scene_fields:
        autopilot_fields, _ap_degraded = _load_autopilot_custom_fields(task_id, issue_id)
        if _ap_degraded:
            degraded_reasons.append("autopilot_config_unavailable")
    else:
        _ap_fields, _ap_degraded = _load_autopilot_custom_fields(task_id, issue_id)
        if _ap_degraded:
            degraded_reasons.append("autopilot_config_unavailable")
        elif _ap_fields:
            autopilot_fields = _ap_fields
    if autopilot_fields:
        scope_excluded: list = []
        configured = list(autopilot_fields)
    else:
        scope_excluded = scope_excluded_field_names(scene_fields, agent_type)
        configured = list(scene_fields)
    rejected = rejected_field_names(configured)
    audit = audit_custom_field_injection(
        requested, configured, env, scope_excluded_names=scope_excluded,
        rejected_names=rejected)
    if degraded_reasons:
        for _a in audit:
            _st = _a.get("status")
            if _st == FIELD_STATUS_NOT_CONFIGURED or (
                    _st == FIELD_STATUS_INJECTION_LOST and env_unreadable):
                _a["status"] = FIELD_STATUS_UNKNOWN
                _a["reason_code"] = FIELD_STATUS_REASON_AUDIT_UNAVAILABLE
    grouped: dict = {}
    for _a in audit:
        grouped.setdefault(_a.get("status") or "", []).append(_a["name"])

    def _names(status: str) -> list:
        return grouped.get(status, [])

    return {
        "task_id": task_id,
        "repo_key": repo_key,
        "scene_id": scene_id,
        "source": "autopilot" if (is_autopilot or autopilot_fields) else "scene",
        "degraded": bool(degraded_reasons),
        "degraded_reasons": degraded_reasons,
        "env_status": env_status,
        "agent_type": agent_type,
        "requested_fields": requested,
        "custom_fields": audit,
        "not_configured": _names(FIELD_STATUS_NOT_CONFIGURED),
        "injection_lost": _names(FIELD_STATUS_INJECTION_LOST),
        "scope_excluded": _names(FIELD_STATUS_SCOPE_EXCLUDED),
        "rejected": _names(FIELD_STATUS_REJECTED),
        "injected_empty": _names(FIELD_STATUS_INJECTED_EMPTY),
        "injected": _names(FIELD_STATUS_INJECTED),
        "unknown": _names(FIELD_STATUS_UNKNOWN),
    }


def _task_env_injection_diagnostic(task_id: str, credential_id: int) -> dict | None:
    """任务终态失败时返回可区分的 custom_fields 注入诊断（Issue #5456 Spec-Med）。

    只在存在「已配置但注入丢失」或来源读取降级时返回；否则 None（不增加正常
    成功路径负担，也不枚举字段全集）。输出仅原因码 + 字段名 + 降级原因，
    绝不含字段值。诊断失败自身不阻断终态写入。
    """
    try:
        from src.kernel.scene_custom_env import (
            FIELD_STATUS_REASON_AUDIT_UNAVAILABLE,
            SCENE_CUSTOM_FIELD_INJECTION_LOST)
        result = _audit_task_custom_fields(task_id, None, credential_id)
        lost = result.get("injection_lost") or []
        degraded = result.get("degraded") or False
        if not lost and not degraded:
            return None
        diag: dict = {"fields": lost}
        if lost:
            diag["reason_code"] = SCENE_CUSTOM_FIELD_INJECTION_LOST
        if degraded:
            diag["degraded"] = True
            diag["degraded_reasons"] = result.get("degraded_reasons") or []
            diag.setdefault("reason_code", FIELD_STATUS_REASON_AUDIT_UNAVAILABLE)
        return diag
    except Exception as e:  # noqa: BLE001 - 诊断失败不阻断终态写入
        log.warning(f"env-audit: task completion diagnostic failed task={task_id}: {e}")
        return None


@router.post("/runtimes/{runtime_id}/tasks/claim-by-tag/{tag}")
async def runtime_claim_by_tag(runtime_id: int, tag: str,
                               body: RuntimeClaimBody | None = None,
                               credential_id: int = Depends(_require_credential)):
    """认领高频路径：async 包装，避免与长请求争线程池。"""
    return await asyncio.to_thread(_claim_by_tag_impl, runtime_id, tag, body, credential_id)


def _claim_by_tag_impl(runtime_id: int, tag: str,
                       body: "RuntimeClaimBody | None", credential_id: int):
    """Claim task by tag + scope isolation (event-dispatch-redesign-v2.md 2.4).

    Workers with engine tags can claim tasks matching their tag and scope.
    """
    task = service.claim_by_tag(
        tag, runtime_id,
        expected_task_id=(body.expected_task_id or None) if body else None,
        expected_event_seq=(body.expected_event_seq or None) if body else None,
        allow_queue=bool(body.allow_queue) if body else False,
    )
    scan_request = False
    if not task:
        try:
            with _runtime_cursor() as c:
                c.execute("SELECT pending_skill_scan FROM agent_runtimes WHERE id=? AND credential_id=?",
                          (runtime_id, credential_id))
                _row = c.fetchone()
                if _row and _row[0]:
                    scan_request = True
        except Exception:
            pass
    if task:
        _attach_skill_scope_meta(task)
        if body and body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}



def _pending_scan_request(runtime_id: int, credential_id: int) -> bool:
    with db_lock:
        c = db.cursor()
        c.execute("SELECT pending_skill_scan FROM agent_runtimes WHERE id=? AND credential_id=?",
                  (runtime_id, credential_id))
        _row = c.fetchone()
        return bool(_row and _row[0])


@router.post("/runtimes/{runtime_id}/tasks/claim-bound")
def runtime_claim_bound(runtime_id: int, body: RuntimeClaimBody,
                        credential_id: int = Depends(_require_credential)):
    """Issue #520 bound claim：按 expected_task_id + expected_event_seq 原子领取指定任务。

    - 鉴权：rta_ 凭据 + runtime 归属校验（他人 runtime → 403）。
    - body 必须成对携带 expected 字段（缺 → 400；只传其一由模型校验 422 拒绝）。
    - 未匹配返回 {"task": null}，不领取/不修改任何其他任务，绝不回退 FIFO。
    - 未部署节点对本路径 404 → 客户端保持许可关闭（不回退通用 claim）。
    """
    _require_runtime_owned(runtime_id, credential_id)
    if not body.expected_task_id or not body.expected_event_seq:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "claim-bound requires expected_task_id and expected_event_seq"})
    task = service.claim(runtime_id,
                         expected_task_id=body.expected_task_id,
                         expected_event_seq=body.expected_event_seq)
    scan_request = False
    if not task:
        scan_request = _pending_scan_request(runtime_id, credential_id)
    else:
        _attach_skill_scope_meta(task)
        if body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}


@router.post("/runtimes/{runtime_id}/tasks/claim-by-tag-bound/{tag}")
def runtime_claim_by_tag_bound(runtime_id: int, tag: str,
                               body: RuntimeClaimBody,
                               credential_id: int = Depends(_require_credential)):
    """Issue #520 bound claim（tag 版）：tag + scope 条件不变，追加 expected 原子校验。

    未匹配返回 {"task": null}，不回退 FIFO；归属校验同 claim-bound。
    """
    _require_runtime_owned(runtime_id, credential_id)
    if not body.expected_task_id or not body.expected_event_seq:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "claim-by-tag-bound requires expected_task_id and expected_event_seq"})
    task = service.claim_by_tag(tag, runtime_id,
                                expected_task_id=body.expected_task_id,
                                expected_event_seq=body.expected_event_seq)
    scan_request = False
    if not task:
        scan_request = _pending_scan_request(runtime_id, credential_id)
    else:
        _attach_skill_scope_meta(task)
        if body.prefer_fallback:
            task["mode"] = "server-fetch"
        else:
            _attach_skill_obs(task)
    return {"task": task, "scan_request": scan_request}


@router.get("/runtimes/{runtime_id}/tasks/claim-capabilities")
def runtime_claim_capabilities(runtime_id: int,
                               credential_id: int = Depends(_require_credential)):
    """Issue #520 能力协商（只读）：客户端 POST bound claim 前确认服务端能力。

    能力位：bound_claim（claim-bound / claim-by-tag-bound）+ task_lookup（lookup）。
    未部署节点 404 → 客户端保持许可关闭，不回退通用 claim。
    """
    _require_runtime_owned(runtime_id, credential_id)
    return {
        "runtime_id": runtime_id,
        "capabilities": {
            "bound_claim": True,
            "task_lookup": True,
        },
    }


@router.get("/runtimes/{runtime_id}/tasks/lookup")
def runtime_task_lookup(runtime_id: int,
                        expected_event_seq: int = 0,
                        credential_id: int = Depends(_require_credential)):
    """Issue #520 许可对号 lookup：按 expected_event_seq 精确查询许可目标任务。

    - 鉴权：与 /runtimes/{id}/tags 同款（rta_ + 归属校验，他人 runtime → 403）。
    - expected_event_seq 缺失或 <=0 → 400（旧任务 event_seq 空/0 不支持）。
    - 纯验证性 SELECT：命中返回身份字段 {task_id, issue_id, event_seq, agent_type,
      created_at}；未命中 {"task": null}（许可保留，等待目标入队）。
    """
    _require_runtime_owned(runtime_id, credential_id)
    if not expected_event_seq or expected_event_seq <= 0:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "message": "lookup requires a positive expected_event_seq"})
    task = service.lookup_task_by_event_seq(runtime_id, expected_event_seq)
    return {"task": task}



class RuntimeClaimBodyV2(RuntimeClaimBody):
    """v2 claim body：v1 字段 + runtime_id 兜底锚（uid 失效时回退 id 认领）。"""
    runtime_id: int = 0


class HeartbeatBodyV2(HeartbeatBody):
    """v2 心跳 body：v1 字段 + engine_uids 数组（uid 优先解析，失效回退 runtime_ids）。"""
    engine_uids: list[str] = []


class CompleteBodyV2(CompleteBody):
    engine_uid: str = ""


class FailBodyV2(FailBody):
    engine_uid: str = ""


class ProgressBodyV2(ProgressBody):
    engine_uid: str = ""


def _lookup_fallback_runtime_id(fallback_runtime_id: int, credential_id: int) -> int:
    """并存期兜底查询：body.runtime_id 属本凭据则返回该行 id，否则 0（不抛）。

    Issue #4349 从 `_resolve_runtime_by_uid` 的内联查询抽出（uid 命中路径保持
    单次查询不变，stale/空 uid 路径才查兜底），供 stale 报告的回退行关联复用。
    """
    if not fallback_runtime_id:
        return 0
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id FROM agent_runtimes WHERE id=? AND credential_id=? LIMIT 1",
            (fallback_runtime_id, credential_id)).fetchone()
    return row[0] if row else 0


def _resolve_runtime_by_uid(engine_uid: str, fallback_runtime_id: int,
                            credential_id: int) -> int:
    """v2 寻址解析：uid → runtime_id（限本 rta_ 凭据），双失效 404 UNKNOWN_ENGINE_UID。

    - uid 命中（agent_runtimes.engine_uid 且 credential_id 匹配）→ 返回该行 id；
    - uid 未命中（失效：引擎删除/合流重派生窗口/未迁移 NULL uid）且
      fallback_runtime_id 非 0 且命中本凭据 → 回退该行 id（并存期兜底）；
    - 双失效 → 404（fail-fast，不静默造行；message 含 NULL uid 引擎的重注册提示）。

    Issue #4349（stale 刷屏治理）：uid 失效由「每请求一条 WARNING」改为
    **一次性 ERROR + 按 (uid, credential_id) 窗口限频**（vod-dev-002 三引擎
    1 小时曾刷 2,733 条 WARNING，占该小时 worker WARNING 36%）；每次失效
    照常计入 grape_runtime_v2_stale_uid_total{source="resolve"} 指标，回退
    命中时把 stale 报告关联到回退行（/runtimes 详情的 stale 标记来源）。
    """
    uid = (engine_uid or "").strip().lower()
    if uid:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT id FROM agent_runtimes WHERE engine_uid=? AND credential_id=? LIMIT 1",
                (uid, credential_id)).fetchone()
        if row:
            return row[0]
        fallback_hit = _lookup_fallback_runtime_id(fallback_runtime_id, credential_id)
        _stale_uid.record_and_log(
            uid, credential_id, "resolve",
            f"v2 resolve: engine_uid not found (stale?): uid={uid} "
            f"credential={credential_id} fallback_runtime_id={fallback_runtime_id}"
            f"{' (fallback hit)' if fallback_hit else ' (no fallback)'}"
            f" — rate-limited: one ERROR per {_stale_uid.log_window_s():.0f}s"
            " per uid+credential; re-register to obtain a fresh uid",
            runtime_ids=(fallback_hit,) if fallback_hit else ())
        if fallback_hit:
            return fallback_hit
    else:
        fallback_hit = _lookup_fallback_runtime_id(fallback_runtime_id, credential_id)
        if fallback_hit:
            return fallback_hit
    raise HTTPException(status_code=404, detail={
        "code": "UNKNOWN_ENGINE_UID",
        "message": f"engine_uid '{uid or '(empty)'}' not found"
                   f"{' and runtime_id fallback missed' if fallback_runtime_id else ''}"
                   " (engine deleted or uid pending backfill; re-register to obtain a fresh uid)"})


def _require_runtime_owned_uid(engine_uid: str, credential_id: int) -> int:
    """v2 归属校验（claim-bound 系）：上报 engine_uid 必须属于该 rta_ 凭据，否则 403。

    对应 v1 的 _require_runtime_owned（runtime_id 口径）；返回解析出的 runtime_id。
    """
    uid = (engine_uid or "").strip().lower()
    with db_lock:
        c = db.cursor()
        row = c.execute(
            "SELECT id FROM agent_runtimes WHERE engine_uid=? AND credential_id=? LIMIT 1",
            (uid, credential_id)).fetchone()
    if not row:
        raise HTTPException(status_code=403, detail={
            "code": 403,
            "message": "engine_uid not owned by this credential"})
    return row[0]


def _claim_body_v1(body: RuntimeClaimBodyV2 | None) -> RuntimeClaimBody | None:
    """v2 claim body → v1 body（剥离 runtime_id 兜底锚，其余字段逐字段透传）。"""
    if body is None:
        return None
    return RuntimeClaimBody(
        supports_obs_url=body.supports_obs_url,
        prefer_fallback=body.prefer_fallback,
        expected_task_id=body.expected_task_id,
        expected_event_seq=body.expected_event_seq,
        allow_queue=body.allow_queue)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim")
def runtime_claim_v2(engine_uid: str, body: RuntimeClaimBodyV2 | None = None,
                     credential_id: int = Depends(_require_credential),
                     request: Request = None):  # type: ignore[assignment]
    """Issue #1011 v2 claim：按 engine_uid 认领（uid 失效回退 body.runtime_id）。

    寻址键转换后直接调 v1 runtime_claim（服务层语义零漂移）；
    payload 与 v1 一致双带 id+uid 三键（engine_uid/engine_name_snapshot/pool_engine_uids）。

    v1 签名是 (runtime_id, request, body, credential_id)，这里必须把 request 原样透传：
    缺参时位置参数错位（body 收到 credential_id 这个 int），每次 uid claim 都 500
    `'int' object has no attribute 'expected_task_id'`，引擎只能退回 claim-by-tag。
    request 放在末位并允许 None：单元测试直接调用本函数时不传 Request，
    `_request_base_url(None)` 返回空串，不影响认领语义。
    """
    rid = _resolve_runtime_by_uid(engine_uid, body.runtime_id if body else 0, credential_id)
    return runtime_claim(rid, request, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim-by-tag/{tag}")
async def runtime_claim_by_tag_v2(engine_uid: str, tag: str,
                            body: RuntimeClaimBodyV2 | None = None,
                            credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 claim-by-tag：uid 寻址 + v1 服务层（tag 匹配/scope 隔离零漂移）。

    Bugfix（同 heartbeat-v2 家族，2026-11-16 E2E 实测线上 500）：v1
    runtime_claim_by_tag 是 async（to_thread 高频路径），v2 必须 async + await。
    """
    rid = _resolve_runtime_by_uid(engine_uid, body.runtime_id if body else 0, credential_id)
    return await runtime_claim_by_tag(rid, tag, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim-bound")
def runtime_claim_bound_v2(engine_uid: str, body: RuntimeClaimBodyV2,
                           credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 claim-bound：归属校验改 uid 口径（他人 uid → 403），其余同 v1。"""
    rid = _require_runtime_owned_uid(engine_uid, credential_id)
    return runtime_claim_bound(rid, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim-by-tag-bound/{tag}")
def runtime_claim_by_tag_bound_v2(engine_uid: str, tag: str,
                                  body: RuntimeClaimBodyV2,
                                  credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 claim-by-tag-bound：归属校验 uid 口径，其余同 v1。"""
    rid = _require_runtime_owned_uid(engine_uid, credential_id)
    return runtime_claim_by_tag_bound(rid, tag, _claim_body_v1(body), credential_id)


@router.get("/runtimes/uid/{engine_uid}/tasks/claim-capabilities")
def runtime_claim_capabilities_v2(engine_uid: str,
                                  credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 能力协商（只读）：uid 形态 + uid_claim 能力位。

    uid_claim=True 是 worker v2-first 的探测锚点（旧服务端该路径 404 空白 →
    worker 判定对端不支持 v2 切换 v1 端点并记忆）；旧客户端 GET v1 路径行为不变。
    """
    rid = _require_runtime_owned_uid(engine_uid, credential_id)
    return {
        "runtime_id": rid,
        "engine_uid": (engine_uid or "").strip().lower(),
        "capabilities": {
            "bound_claim": True,
            "task_lookup": True,
            "uid_claim": True,
        },
    }


@router.post("/heartbeat-v2")
async def runtime_heartbeat_v2(body: HeartbeatBodyV2, request: Request,
                         credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 心跳：engine_uids 优先解析、失效回退 runtime_ids、全失效不造行。

    解析后委托 v1 runtime_heartbeat（心跳全逻辑共用，语义零漂移）；
    uid 失效条目仅日志取证（不造行，防 -cred0 孤儿），回退语义见 v2 spec §2.3。

    Bugfix（E2E 2026-11-16 实测 6884/6884 全 500）：v1 runtime_heartbeat 是 async
    （asyncio.to_thread 包装），sync def + 裸调返回 coroutine → resp[...] 赋值
    TypeError → 500。本函数必须 async 并 await 委托调用；uid 解析段照 v1 口径
    交线程池，不占事件循环。
    """

    def _resolve_uids() -> tuple[list[int], list[str]]:
        resolved_ids: list[int] = []
        stale_uids: list[str] = []
        with db_lock:
            c = db.cursor()
            for _uid in (body.engine_uids or []):
                uid = str(_uid or "").strip().lower()
                if not uid:
                    continue
                row = c.execute(
                    "SELECT id FROM agent_runtimes WHERE engine_uid=? AND credential_id=? LIMIT 1",
                    (uid, credential_id)).fetchone()
                if row:
                    resolved_ids.append(row[0])
                else:
                    stale_uids.append(uid)
        return resolved_ids, stale_uids

    resolved_ids, stale_uids = await asyncio.to_thread(_resolve_uids)
    for uid in stale_uids:
        _stale_uid.record_and_log(
            uid, credential_id, "heartbeat",
            f"heartbeat-v2: engine_uid not found (stale, no row created): "
            f"uid={uid} credential={credential_id} — rate-limited: one ERROR per "
            f"{_stale_uid.log_window_s():.0f}s per uid+credential; re-register to "
            "obtain a fresh uid",
            runtime_ids=body.runtime_ids or [])
    merged = list(resolved_ids)
    for rid in (body.runtime_ids or []):
        if rid not in merged:
            merged.append(rid)
    if stale_uids and not (body.runtime_ids or []):
        _stale_uid.record_heartbeat_lost(
            credential_id,
            f"heartbeat-v2: {len(stale_uids)} stale engine_uid(s) with no "
            f"runtime_ids fallback — heartbeat lost (uids={stale_uids} "
            f"credential={credential_id}); re-register to obtain fresh uids")
    v1_body = HeartbeatBody(**{**body.model_dump(), "runtime_ids": merged})
    resp = await runtime_heartbeat(v1_body, request, credential_id)
    resp["engine_uids_resolved"] = len(resolved_ids)
    resp["engine_uids_stale"] = len(stale_uids)
    return resp


def _validate_task_engine_uid(task_id: str, engine_uid: str) -> None:
    """Issue #1011 上报 v2：按 uid 校验任务归属（任务行 engine_uid 快照 vs 上报引擎 uid）。

    - 上报 uid 与任务行快照不一致 → 403 TASK_ENGINE_UID_MISMATCH（明确拒绝，
      替代 v1 仅按 runtime_id 归属的口径）；
    - 任务行 uid 为空（legacy 任务/未迁移）→ 放行走 v1 语义（兼容期）。
    """
    uid = (engine_uid or "").strip().lower()
    if not uid:
        return
    with db_lock:
        c = db.cursor()
        row = c.execute("SELECT engine_uid FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    task_uid = (row[0] or "").strip().lower() if row else ""
    if task_uid and task_uid != uid:
        raise HTTPException(status_code=403, detail={
            "code": "TASK_ENGINE_UID_MISMATCH",
            "message": f"task '{task_id}' belongs to engine_uid '{task_uid}', "
                       f"reported by '{uid}'"})


@router.post("/tasks/{task_id}/complete-v2")
def runtime_task_complete_v2(task_id: str, body: CompleteBodyV2,
                             credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 完成（幂等）：按 uid 校验任务归属后委托 v1 逻辑。

    [PR #2326 审查修复 · Spec-1] 先 ensure_task_access 再 _validate_task_engine_uid：
    uid 校验的 403 TASK_ENGINE_UID_MISMATCH 会泄露任务存在性与真实 engine_uid，
    归属校验（404 与任务不存在同形）必须先行，消除同形性破口。
    """
    ensure_task_access(task_id, credential_id)
    _validate_task_engine_uid(task_id, body.engine_uid)
    v1_body = CompleteBody(result_text=body.result_text, exit_code=body.exit_code,
                           session_id=body.session_id, work_dir=body.work_dir,
                           engine=body.engine, run_token=body.run_token,
                           # Issue #5281：v2 必须同步透传一手错误帧，否则按 uid 上报
                           # 的任务失败原因仍会退化成进度叙述。
                           task_errors=body.task_errors,
                           write_denied=body.write_denied)
    return runtime_task_complete(task_id, v1_body, credential_id)


@router.post("/tasks/{task_id}/fail-v2")
def runtime_task_fail_v2(task_id: str, body: FailBodyV2,
                         credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 失败：按 uid 校验任务归属后委托 v1 逻辑。

    [PR #2326 审查修复 · Spec-1] 先 ensure_task_access 再 _validate_task_engine_uid
    （同 complete-v2：404 同形先行，403 uid 泄露面后置）。
    """
    ensure_task_access(task_id, credential_id)
    _validate_task_engine_uid(task_id, body.engine_uid)
    v1_body = FailBody(error=body.error, failure_reason=body.failure_reason,
                       exit_code=body.exit_code, run_token=body.run_token,
                       error_code=body.error_code)
    return runtime_task_fail(task_id, v1_body, credential_id)


@router.post("/tasks/{task_id}/progress-v2")
def runtime_task_progress_v2(task_id: str, body: ProgressBodyV2,
                             credential_id: int = Depends(_require_credential)):
    """Issue #1011 v2 进度：按 uid 校验任务归属后委托 v1 逻辑。

    [PR #2326 审查修复 · Spec-1] 先 ensure_task_access 再 _validate_task_engine_uid
    （同 complete-v2：404 同形先行，403 uid 泄露面后置）。
    """
    ensure_task_access(task_id, credential_id)
    _validate_task_engine_uid(task_id, body.engine_uid)
    v1_body = ProgressBody(summary=body.summary, step=body.step, total=body.total)
    return runtime_task_progress(task_id, v1_body, credential_id)


@router.post("/tasks/{task_id}/skill-zip")
def runtime_task_skill_zip(task_id: str, credential_id: int = Depends(_require_credential)):
    """v3.0 服务端代拉（降级链 ②）：worker URL 直连失败的兜底。

    服务端现查 file_path → get_skill_zip_bytes（自动走 zip_cache：
    命中零 OBS / miss 拉 OBS 更新缓存）→ base64 返回。

    [Issue #4422] 同口径归属校验：skill 包按 task_id 下发，跨归属请求 404。
    """
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    skill = (task.get("skill") or "").strip()
    if not skill:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "task has no skill"})
    try:
        from src.domains.runtime.storage import get_skill_zip_bytes
        _okey = _resolve_task_skill_object_key(task)
        if not _okey:
            raise HTTPException(status_code=404, detail={"code": 404, "message": "skill not on OBS"})
        _zip = get_skill_zip_bytes(_okey)
        if not _zip:
            raise HTTPException(status_code=502, detail={"code": 502, "message": "OBS fetch failed"})
        import base64 as _b64
        return {"zip_base64": _b64.b64encode(_zip).decode()}
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"skill-zip fetch failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"fetch failed: {e}"})


@router.post("/tasks/{task_id}/start")
def runtime_task_start(task_id: str, body: TaskStartBody | None = None,
                       credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    t = service.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    _st = str(t.get("status") or "").strip().lower()
    if _st in ("completed", "failed", "cancelled", "timeout_failed"):
        raise HTTPException(status_code=409,
                            detail={"code": 409, "message": f"task already {_st}"})
    _owned, _why = service.task_owned_by_credential(task_id, credential_id)
    if not _owned:
        log.warning(f"task_start rejected: task={task_id} status={_st} "
                    f"credential_id={credential_id} reason={_why}")
        raise HTTPException(status_code=409,
                            detail={"code": 409,
                                    "message": f"task not claimable by this engine ({_why})"})
    _wi = (body.workspace_identity if body else None)
    if _wi and not _merge_workspace_identity(t, _wi):
        log.warning(f"task_start workspace_identity not merged task={task_id} "
                    f"event_seq={t.get('event_seq') or '-'}")
    if _st == "running" and str(t.get("started_at") or "").strip():
        return {"status": "running"}
    service.update_task_status(task_id, "running")
    return {"status": "running"}


@router.post("/tasks/{task_id}/progress")
def runtime_task_progress(task_id: str, body: ProgressBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    service.enqueue_async_report("progress", task_id, {"msg": body.summary, "step": body.step, "total": body.total})
    return {"status": "ok"}


@router.post("/tasks/{task_id}/messages")
def runtime_task_messages(task_id: str, body: MessagesBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if task and task.get("status") in ("failed", "cancelled", "completed"):
        raise HTTPException(status_code=410, detail={"code": 410, "message": f"task already {task.get('status')}"})
    _requeue_guarded = False
    if task and task.get("status") == "queued":
        try:
            _requeue_guarded = service.recently_force_requeued(task_id)
        except Exception as _ge:
            log.warning(f"auto-fix: requeue guard check failed for {task_id}: {_ge}")
    if task and task.get("status") in ("queued", "dispatched") and not _requeue_guarded:
        _msg_owned, _msg_why = service.task_owned_by_credential(task_id, credential_id)
        if _msg_owned:
            try:
                service.update_task_status(task_id, "running")
                log.info(f"auto-fix: task {task_id} status {task.get('status')} -> running (messages reported)")
            except Exception as e:
                log.warning(f"auto-fix: failed to update task {task_id} to running: {e}")
        else:
            log.warning(f"auto-fix skipped: task={task_id} status={task.get('status')} "
                        f"credential_id={credential_id} reason={_msg_why} "
                        f"(stale worker receipt on reassigned task)")
    _count = sum(1 for m in (body.messages or []) if isinstance(m, dict))
    _seq_start = service.peek_next_seq(task_id)
    _receipt = service.enqueue_async_report("messages", task_id, body.messages,
                                            seq_start=_seq_start, task=task)
    if isinstance(_receipt, dict) and _receipt.get("count"):
        return {"status": "ok", **_receipt}
    return {"status": "ok", "count": _count, "seq_start": _seq_start,
            "seq_end": _seq_start + _count - 1 if _count > 0 else _seq_start - 1}


@router.post("/tasks/{task_id}/usage")
def runtime_task_usage(task_id: str, body: UsageBody, credential_id: int = Depends(_require_credential)):
    """LLM 用量上报(追加台账)。

    历史实现是 `UPDATE agent_tasks SET usage_json=?` —— 那是**破坏性**的:
    usage_json 存的是会话续接指针 {session_id, work_dir, engine}(由 /complete →
    complete_task 写,被 routes/events.py / im/handler_async.py / routes/chat.py 消费),
    一旦真有引擎上报用量就会冲掉指针、破坏多轮续接与 B2 引擎守卫。
    现改为追加落 obs_llm_usage,按 (task_id, seq) 幂等去重,不碰 usage_json。
    见 docs/weekly-07/observability-llm-usage-design.md §3.2/§4.2。

    [Issue #4422] 同口径归属校验：用量台账按 task_id 追加，跨归属上报 404。
    """
    ensure_task_access(task_id, credential_id)
    usage = {
        "provider": body.provider, "model": body.model,
        "input": body.input, "output": body.output,
        "cache_read": body.cache_read or body.cache,
        "cache_write": body.cache_write, "reasoning": body.reasoning,
        "turn": body.turn, "cost_usd": body.cost_usd, "cost_status": body.cost_status,
    }
    try:
        from src.domains.insight.public import record_usage
        record_usage(task_id, [usage], source=body.source or "report")
    except Exception as e:
        log.warning(f"record usage ledger failed task={task_id}: {e}")
    try:
        from src.domains.insight.public import record_llm_usage
        record_llm_usage(body.provider, body.model, body.input, body.output,
                         body.cache_read or body.cache)
    except Exception:
        pass
    return {"status": "ok"}


@router.post("/tasks/{task_id}/complete")
def runtime_task_complete(task_id: str, body: CompleteBody, credential_id: int = Depends(_require_credential)):
    """完成（幂等）：解析结构化 output → finalize_event_archive → update_event_complete。

    C（stream-end-finalize-single-signal-design.md）：worker 进程结束 = 流结束，单信号终态。
    落 stream_ended（仪器）+ finalize_by_stream_end（优先已显式 self_report 的结构化结论）；
    不再区分自报/普通技能、不再等双信号。

    [Issue #4422] 同口径归属校验：任务终态写入按 task_id，跨归属 complete 404
    （防跨 runtime/跨账号恶意终态污染；正常 stale 上报由 run_token 409 守卫兜底）。
    """
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    if not body.run_token:
        pass
    else:
        _guard = service.validate_run_token(task, body.run_token)
        if _guard == "stale":
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": "stale report (run_token mismatch), task likely requeued or rerun"})
    _usage = {"session_id": body.session_id, "work_dir": body.work_dir, "engine": body.engine,
              "write_denied": bool(body.write_denied)}
    service.set_task_signal(task_id, "stream_ended")
    # Issue #5281：worker 上报的 turn/stream 级 error 帧透传收口，作为 failure_info
    # 的首选证据源（无帧时收口继续按进程退出信息兜底）。
    service.finalize_by_stream_end(task_id, body.result_text or "", body.exit_code,
                                   usage=_usage, task_errors=body.task_errors)
    resp = {"status": "completed"}
    if body.exit_code:
        diag = _task_env_injection_diagnostic(task_id, credential_id)
        if diag:
            resp["env_audit"] = diag
    return resp


@router.post("/tasks/{task_id}/fail")
def runtime_task_fail(task_id: str, body: FailBody, credential_id: int = Depends(_require_credential)):
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    if body.run_token:
        _guard = service.validate_run_token(task, body.run_token)
        if _guard == "stale":
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": "stale report (run_token mismatch), task likely requeued or rerun"})
    else:
        if str(task.get("status") or "").strip().lower() == "running":
            _fail_owned, _fail_why = service.task_owned_by_credential(task_id, credential_id)
            if not _fail_owned:
                log.warning(f"fail rejected: task={task_id} running on another engine "
                            f"credential_id={credential_id} reason={_fail_why}")
                raise HTTPException(status_code=409,
                                    detail={"code": "task_superseded",
                                            "message": f"fail rejected for a task running on "
                                                       f"another engine ({_fail_why})"})
    service.fail_task(task_id, body.error or body.failure_reason or "unknown error",
                      exit_code=body.exit_code, error_code=body.error_code)
    resp = {"status": "failed"}
    diag = _task_env_injection_diagnostic(task_id, credential_id)
    if diag:
        resp["env_audit"] = diag
    return resp


@router.post("/tasks/{task_id}/requeue")
def runtime_task_requeue(task_id: str, body: RequeueBody = RequeueBody(),
                         credential_id: int = Depends(_require_credential)):
    """客户端并发冲突跳过时回滚任务为 queued（避免 dispatched 悬空卡死，见 seq#622 教训）。

    `force=True`（Issue #4449）：容量预检超限排队时，worker 刚写过 task_messages，
    #1071 活跃度守卫会拒收回队（recycled=False → 任务悬在 running）。force 跳过该守卫
    并把 created_at 推到队尾，避免同一任务被立即重认领形成热循环。
    """
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    ok = service.requeue_task(task_id, force=bool(body.force),
                              expect_started_at=body.run_token or None,
                              queue_wait=str(body.queue_wait or ""))
    return {"status": "requeued", "recycled": ok}


@router.post("/runtimes/{runtime_id}/recover-orphans")
def runtime_recover_orphans(runtime_id: int, body: RecoverOrphansBody | None = None,
                            credential_id: int = Depends(_require_credential)):
    """启动/重注册时清理该 runtime 遗留的 dispatched/running 任务（置回 queued）。

    2026-10-08 自噬循环修复（生产 exec#310 实锤）：
    部署类任务流程中包含"重启 master"——master 重启导致 worker 心跳断 3 次
    触发 _reregister → recover_orphans 一刀切把**正在执行**的任务置回 queued
    → worker 重新 claim 从头再跑 → 又重启 master → 循环。任务的本地进程
    从头到尾没死过，不是孤儿。

    修复（与 service.py claim 兜底回收的活跃度检查同一思路）：
    1. 活跃度检查：task_messages 最近 RECOVER_ACTIVITY_WINDOW（1200s，兼容
       hermes 长命令静默窗口 + 分次等待策略）内有新消息 → agent 还在跑，
       跳过回炉（真孤儿不会有新消息）。
    2. attempts 封顶：回炉时 attempts+1，attempts>=3 的任务直接置 failed
       （此前 recover_orphans 不维护 attempts，无限回炉无封顶）。

    2026-10-19 Issue #370：任务年龄宽限期闸门（在活跃度检查之前）。
    刚派发的新任务引擎尚未输出首条 task_messages，活跃度检查必然判 0 消息
    → 误判孤儿 → 每轮 worker 注册/心跳触发的回收都 attempts+1 → 封顶强制
    failed（事件 #13485：28 秒判死，同类失败已 10 次）。加年龄闸门：started_at
    （NULL 兜底 created_at）距 now 不足 RECOVER_GRACE_SECONDS（默认 300s，
    覆盖队列出队+引擎冷启动上界）直接 skipped，attempts 不变、不回炉。
    """
    from src.domains.runtime.engine.task_activity import (RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS,
                                       has_recent_activity)
    RECOVER_ACTIVITY_WINDOW = RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS
    RECOVER_MAX_ATTEMPTS = int(os.environ.get("RECOVER_MAX_ATTEMPTS", "3"))
    RECOVER_GRACE_SECONDS = int(os.environ.get("RECOVER_GRACE_SECONDS", "300"))
    _now = datetime.now(timezone.utc)
    _active_cutoff = (_now - timedelta(seconds=RECOVER_ACTIVITY_WINDOW)).isoformat()
    _grace_cutoff_dt = _now - timedelta(seconds=RECOVER_GRACE_SECONDS)
    _active_whitelist = set((body.active_task_ids if body else []) or [])
    CLAIM_NO_SESSION_FAIL_SECONDS = int(os.environ.get("CLAIM_NO_SESSION_FAIL_SECONDS", "90"))
    RECENT_MESSAGE_ACTIVE_SECONDS = int(os.environ.get("RUNTIME_RECENT_MESSAGE_ACTIVE_SECONDS", "180"))
    recovered, skipped_active, force_failed, skipped_young = [], [], [], []
    _fail_reason_by_tid: dict[str, str] = {}
    skipped_active_reason = {}
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT t.id, t.attempts, t.runtime_id, t.event_seq, t.started_at, t.created_at, "
            "COALESCE(t.runtime_session_id,''), "
            "(SELECT MAX(m.created_at) FROM task_messages m WHERE m.task_id=t.id) "
            "FROM agent_tasks t WHERE t.runtime_id=? AND t.status IN ('dispatched','running')",
            (runtime_id,))
        rows = c.fetchall()
        _seq_by_tid = {}
        for tid, attempts, rid, ev_seq, _sa, _ca, _rs, _lm in rows:
            _seq_by_tid[tid] = ev_seq
        for tid, attempts, rid, _ev_seq, started_at, created_at, _rsid, _last_msg in rows:
            if tid in _active_whitelist:
                skipped_active.append(tid)
                skipped_active_reason[tid] = "active_whitelist"
                continue
            _lm_ts = parse_dt(_last_msg) if _last_msg else None
            if _lm_ts is not None and (_now.timestamp() - _lm_ts) <= RECENT_MESSAGE_ACTIVE_SECONDS:
                skipped_active.append(tid)
                skipped_active_reason[tid] = "recent_message"
                continue
            _age_base = started_at or created_at
            _age_seconds = None
            if _age_base:
                try:
                    _age_dt0 = datetime.fromisoformat(_age_base)
                    if _age_dt0.tzinfo is None:
                        _age_dt0 = _age_dt0.replace(tzinfo=timezone.utc)
                    _age_seconds = (_now - _age_dt0).total_seconds()
                except Exception:
                    _age_seconds = None
            if (not (_rsid or "").strip()) and (attempts or 0) >= 1 \
                    and _age_seconds is not None \
                    and _age_seconds >= CLAIM_NO_SESSION_FAIL_SECONDS:
                c.execute(
                    "UPDATE agent_tasks SET status='failed', attempts=?, "
                    "result_text=?, completed_at=? WHERE id=? AND status IN ('dispatched','running')",
                    ((attempts or 0) + 1,
                     "claimed but the engine session never started "
                     "(runtime_session_id empty; the worker never spawned the engine process)",
                     _now.isoformat(), tid))
                if rid and rid > 0:
                    from src.domains.runtime.engine.service import release_busy_slot
                    release_busy_slot(rid, cursor=c)
                force_failed.append(tid)
                _fail_reason_by_tid[tid] = (
                    "claimed but the engine session never started "
                    "(runtime_session_id empty)")
                continue
            if _age_seconds is not None:
                try:
                    _age_dt = datetime.fromisoformat(_age_base)
                    if _age_dt.tzinfo is None:
                        _age_dt = _age_dt.replace(tzinfo=timezone.utc)
                    if _age_dt > _grace_cutoff_dt:
                        skipped_young.append(tid)
                        continue
                except Exception:
                    pass
            try:
                c.execute(
                    "SELECT 1 FROM task_messages WHERE task_id=? AND created_at > ? LIMIT 1",
                    (tid, _active_cutoff))
                if c.fetchone():
                    skipped_active.append(tid)
                    skipped_active_reason[tid] = "recent_activity"
                    continue
            except Exception:
                pass
            _att = (attempts or 0) + 1
            _pool_fill = ""
            try:
                c.execute("SELECT agent_type FROM agent_tasks WHERE id=?", (tid,))
                _pr = c.fetchone()
                if _pr and _pr[0]:
                    _pool_fill = _pr[0]
            except Exception:
                pass
            c.execute(
                "UPDATE agent_tasks SET attempts=?, "
                "status=CASE WHEN ? >= ? THEN 'failed' ELSE 'queued' END, "
                "started_at=CASE WHEN ? >= ? THEN started_at ELSE NULL END, "
                "result_text=CASE WHEN ? >= ? "
                "THEN 'recover-orphans attempts cap reached (possible self-restart loop)' "
                "ELSE result_text END, "
                "runtime_id=CASE WHEN ? >= ? THEN runtime_id ELSE 0 END, "
                "pool_tag=CASE WHEN ? < ? AND pool_tag='' "
                "THEN ? ELSE pool_tag END, "
                "pool_agent_type=CASE WHEN ? < ? AND pool_agent_type='' "
                "THEN ? ELSE pool_agent_type END "
                "WHERE id=?",
                (_att,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS,
                 _att, RECOVER_MAX_ATTEMPTS, _pool_fill,
                 _att, RECOVER_MAX_ATTEMPTS, _pool_fill, tid))
            if _att >= RECOVER_MAX_ATTEMPTS:
                force_failed.append(tid)
                _fail_reason_by_tid[tid] = (
                    "recover-orphans attempts cap reached (possible self-restart loop)")
            else:
                recovered.append(tid)
            if rid and rid > 0:
                from src.domains.runtime.engine.service import release_busy_slot
                release_busy_slot(rid, cursor=c)
        db.commit()
    for _tid in recovered:
        try:
            from src.domains.runtime.engine.service import sync_task_session_token
            _new_tk = sync_task_session_token(_tid, force=True)
            if not _new_tk:
                log.warning(f"recover-orphans: token reissue returned empty for task {_tid}")
        except Exception as _tke:  # noqa: BLE001 - 换发失败不阻断判死/回炉主流程
            log.warning(f"recover-orphans: token reissue failed for task {_tid}: {_tke}")
    for tid in force_failed:
        _seq = _seq_by_tid.get(tid)
        if not _seq:
            continue
        try:
            from src.api.event_store import update_event_complete
            from src.domains.runtime.agents.failure_info import build_failure_info
            _reason = _fail_reason_by_tid.get(tid) or (
                "recover-orphans attempts cap reached (possible self-restart loop)")
            update_event_complete(
                _seq, "failed", exit_code=1,
                completed_at=datetime.now(timezone.utc).isoformat(),
                result=f"{_reason}, 任务判死",
                failure_info=build_failure_info(
                    error_type="AttemptsExhausted", phase="recover",
                    message=_reason, exit_code=1))
        except Exception as e:
            log.warning(f"recover-orphans event writeback failed tid={tid}: {e}")
    if recovered or skipped_active or force_failed or skipped_young:
        log.info(f"recover-orphans runtime={runtime_id}: recovered={recovered} "
                 f"skipped_active={skipped_active} skipped_active_reason={skipped_active_reason} "
                 f"skipped_young={skipped_young} force_failed={force_failed}")
    return {"message": "orphans recovered", "recovered": recovered,
            "skipped_active": skipped_active, "skipped_active_reason": skipped_active_reason,
            "skipped_young": skipped_young, "force_failed": force_failed}



@router.get("/tasks/{task_id}/status", operation_id="runtime_task_status", summary="Task status polling", description="Task status polling (chat front-end D5 typewriter fallback). Issue #539: also the authorized query path referenced by pipeline segment output.task_ref.query_path — returns full result_text for authorized callers; pipeline summaries only carry a redacted result_ref summary.")
def get_task_status(task_id: str, user: dict = Depends(require_no_session_token)):
    """任务状态轮询（chat 前端用，D5 打字机降级）。"""
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    return {
        "id": task["id"],
        "status": task["status"],
        "result_text": task.get("result_text") or "",
        "exit_code": task.get("exit_code"),
        "errors": task.get("errors") or "",
        "created_at": task.get("created_at"),
        "started_at": task.get("started_at"),
        "completed_at": task.get("completed_at"),
    }

def _cwd_or_derived(cwd: str, repo_key: str, agent_type: str, issue_id: str, task_id: str,
                    pr_number: str = "") -> str:
    """任务工作目录：原值为空时按平台同一规则推导。

    `agent_tasks.cwd` 只有部分入队路径会回填；走 claim 的任务常常留空——worker 执行时
    自己按 get_agent_workdir 算路径，但不回写库。接管要靠这个路径在本地建工作区，
    空值会让接管直接失败（本地环境实测就是空字符串）。
    """
    if cwd or not repo_key or not agent_type:
        return cwd
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_workdir
        return get_agent_workdir(repo_key, agent_type, issue_id or "", pr_number)
    except Exception as e:
        log.warning(f"cwd fallback failed (task={task_id}): {e}")
        return cwd

@router.get("/issues/takeover-context", operation_id="runtime_takeover_context", summary="Takeover context for an issue", description="Returns the running task's full context (prompt, env_extra, messages) for interactive takeover in dsh-web.")
def takeover_context(repo_key: str = Query(..., description="Repository key (e.g. gitcode:owner/repo)"),
                     issue_number: str = Query(..., description="Issue number (without #)"),
                     user: dict = Depends(require_no_session_token)):
    """接管上下文：按 Issue 号查正在运行的任务，返回完整字段 + 最近 200 条消息。

    一次调用拿到全部续接所需数据：
    - prompt / env_extra / skill / cwd → 重建执行环境
    - messages（最近 200 条）→ agent 的思考和操作历史
    - task_id → 用于后续 cancel

    [Issue #6083] 与 /tasks/{task_id}/detail 同口径收口：
    - 任务归属校验（所属用户 / 仓库成员 / 平台管理员）先于读消息与组装响应；
    - env_extra 解密后由服务端按键名脱敏，明文凭据不再出网；
    - 越权与任务不存在同形 404，不泄露任务存在性。
    """
    from src.kernel.session_manager import db, db_lock
    _issue_id = f"#{issue_number.lstrip('#')}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT id, status, agent_type, skill, prompt, env_extra, cwd, runtime_id, repo_key, issue_id "
            "FROM agent_tasks "
            "WHERE repo_key=? AND issue_id=? AND status IN ('running','dispatched') "
            "ORDER BY created_at DESC LIMIT 1",
            (repo_key, _issue_id))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="not found")
    task_id, status, agent_type, skill, prompt, env_extra, cwd, runtime_id, task_repo_key, task_issue_id = row
    ensure_task_user_access(task_id, user)
    messages = service.list_task_messages_recent(task_id, limit=200)
    env_extra_error = ""
    try:
        from src.domains.runtime.engine.env_extra_security import (
            decrypt_env_extra_with_status, redact_env_extra,
        )
        _cred_id = service.runtime_credential_id(runtime_id)
        _env_ctx, env_extra_error = decrypt_env_extra_with_status(
            env_extra, task_id=task_id, credential_id=_cred_id)
        _env_ctx = redact_env_extra(_env_ctx if isinstance(_env_ctx, dict) else {})
        env_extra = json.dumps(_env_ctx if isinstance(_env_ctx, dict) else {},
                               ensure_ascii=False)
    except Exception as _env_e:
        log.warning(f"takeover_context: env_extra 解密失败，返回空对象 task={task_id}: {_env_e}")
        env_extra = "{}"
    return {
        "task_id": task_id,
        "status": status,
        "agent_type": agent_type or "",
        "skill": skill or "",
        "prompt": prompt or "",
        "env_extra": env_extra or "{}",
        "env_extra_error": env_extra_error,
        "cwd": cwd or "",
        "runtime_id": runtime_id or 0,
        "repo_key": task_repo_key or "",
        "issue_id": task_issue_id or "",
        "messages": messages,
    }


@router.get("/tasks/{task_id}/detail", operation_id="runtime_task_detail", summary="Task detail (takeover)", description="Returns full task fields for interactive takeover: prompt, env_extra, skill, cwd, etc.")
def get_task_detail(task_id: str, user: dict = Depends(require_no_session_token_or_admin)):
    """任务详情（接管用）：返回完整字段供 dsh-web 创建交互式 session。

    [Issue #6083] 任一端点不得成为越权读取面：
    - 归属校验（任务所属用户 / 仓库成员 / 平台管理员）先于读任务与组装响应，
      越权与任务不存在同形 404，不泄露存在于否；
    - 即使有权限，`env_extra` 也由服务端按键名脱敏（token/key/secret/password 等，
      含 GRAPEKEY/GRAFANAKEY），客户端正则不覆盖的键不再明文出网。
    """
    ensure_task_user_access(task_id, user)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="not found")
    from src.domains.runtime.engine.env_extra_security import redact_env_extra
    _env_extra = redact_env_extra(task.get("env_extra") or {})
    from src.kernel.pr_scope import pr_number_from_env_extra
    _pr_cwd = pr_number_from_env_extra(task.get("env_extra"))
    _cwd = _cwd_or_derived(task.get("cwd") or "", task.get("repo_key") or "",
                           task.get("agent_type") or "", task.get("issue_id") or "", task_id,
                           _pr_cwd)
    return {
        "id": task["id"],
        "status": task["status"],
        "agent_type": task.get("agent_type") or "",
        "skill": task.get("skill") or "",
        "prompt": task.get("prompt") or "",
        "env_extra": _env_extra,
        "env_extra_error": task.get("env_extra_error") or "",
        "cwd": _cwd,
        "repo_key": task.get("repo_key") or "",
        "issue_id": task.get("issue_id") or "",
        "runtime_id": task.get("runtime_id") or 0,
        "event_seq": task.get("event_seq") or 0,
        "server_url": task.get("server_url") or "",
    }


@router.get("/tasks/{task_id}/state")
def runtime_task_state(task_id: str, credential_id: int = Depends(_require_credential)):
    """worker 端轻量状态查询：只返回 status，用于 sid 看门狗检测幽灵任务。

    worker 的 active_sessions 是内存 set，_wrap 的 finally 在 opencode 进程
    hang 住时永远不执行 → sid 永久泄漏 → 同 sid 后续任务全部被假冲突挡住。
    worker 主循环定期调本端点查 active_tasks 里的 task 是否已在服务端终态，
    是则主动清理 active_sessions（seq#1485 根因）。

    [Issue #4422] 同口径归属校验：任务状态按 task_id 读取，跨归属请求 404
    （对非法调用方与「任务不存在」同形）。任务不存在的 {"status":"not_found"}
    语义保留——worker 客户端对 404 会走 RuntimeGoneError 重注册链路
    （"runtime" 在 path 前缀内），看门狗依赖 not_found 值做幽灵清理，不可破坏。
    """
    task = service.get_task(task_id)
    if not task:
        return {"status": "not_found"}
    ensure_task_access(task_id, credential_id)
    return {"status": task.get("status") or ""}


@router.post("/tasks/{task_id}/cancel", operation_id="runtime_task_cancel", summary="Cancel task", description="Cancels a task (status=cancelled); the worker exits on the next heartbeat.")
def cancel_task(task_id: str, user: dict = Depends(require_no_session_token)):
    """取消任务（M2-5）：置 cancelled；执行侧由 worker 感知退出。"""
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    service.cancel_task(task_id)
    if (task.get("event_type") or "") == "autopilot_event" and task.get("event_seq"):
        try:
            from src.domains.runtime.engine.scheduler import _update_execution_result
            _update_execution_result(int(task["event_seq"]), "cancelled", error="用户手动终止")
        except Exception as e:
            log.warning(f"Cancel: autopilot exec sync failed (task={task_id}, event_seq={task.get('event_seq')}): {e}")
    return {"message": f"任务 {task_id} 已取消", "status": "cancelled"}


@router.post("/tasks/{task_id}/converge-event", operation_id="runtime_task_converge_event",
             summary="Converge event state to task terminal state",
             description="Issue #587 compensation entry: task already terminal (completed/failed/cancelled) "
                         "but associated event stuck running/pending (report lost). Converges event to the "
                         "task's terminal status. Idempotent; safe to call repeatedly.")
def converge_event(task_id: str, user: dict = Depends(require_no_session_token)):
    """Issue #587：回报丢失补偿重试入口——按任务终态强制收敛关联事件（幂等）。"""
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    _res = service.converge_event_to_task(task_id)
    log.info(f"converge-event: task={task_id} by={user.get('username', '')} result={_res.get('status')}")
    if task.get("event_seq"):
        try:
            from src.domains.runtime.routes.events import _audit_admin_action
            _audit_admin_action(task.get("repo_key", "") or "", int(task["event_seq"]),
                                "converge-event", user, task_id=task_id)
        except Exception as _ae:
            log.warning(f"converge-event: audit failed for task={task_id}: {_ae}")
    return _res


def _terminal_task_ids_by_event_engine(cursor, rids, status: str = "") -> set:
    """Issue #4846：runtime_id=0 的终态任务按事件侧引擎归属兜底（单一来源）。

    no-progress 重派归零 runtime_id 后未被再认领、sweeper 收口 failed 的任务，
    事件侧仍保留真实执行引擎（events.runtime 实例名，claim 时回填）。这里把
    「事件归属命中 rids 集合」的 runtime_id=0 终态任务找出来，供设备任务视图
    （/runtimes/{rid}/tasks）与凭据任务聚合（/credentials/{cid}/tasks）共用，
    避免两视图统计口径分叉。

    - 仅 runtime_id=0 且终态（canonical `TERMINAL_TASK_STATUSES`）的小子集走兜底，
      正常 claim 路径的任务不受影响；
    - 候选扫描按 created_at 倒序取最近 `_FALLBACK_TASK_SCAN_LIMIT` 条，给
      `id IN (...)` 兜底集合封顶，避免历史任务累积触达 SQL 变量上限或拖慢列表接口；
    - 批量按 event_seq 一次查 events，实例名解析走 resolve_instance_id
      （双名匹配 + 可用性过滤，与事件详情兜底同源），无逐行 N+1；
    - 兜底查询失败时记 warning（不静默），便于运维发现归属缺口复现。
    """
    from src.kernel.task_states import TERMINAL_TASK_STATUSES

    rid_set = {int(r) for r in (rids or []) if r}
    if not rid_set:
        return set()
    term_ph = ",".join("?" for _ in TERMINAL_TASK_STATUSES)
    sql = ("SELECT id, event_seq FROM agent_tasks "
           "WHERE COALESCE(runtime_id,0)=0 AND event_seq>0 "
           f"AND status IN ({term_ph})")
    params: list = list(TERMINAL_TASK_STATUSES)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(_FALLBACK_TASK_SCAN_LIMIT)
    try:
        rows = cursor.execute(sql, params).fetchall()
    except Exception as e:
        log.warning(f"issue4846 attribution fallback task scan failed: {e}")
        return set()
    if not rows:
        return set()
    seqs = sorted({int(r[1]) for r in rows if r[1]})
    if not seqs:
        return set()
    ph = ",".join("?" for _ in seqs)
    try:
        ev_rows = cursor.execute(
            f"SELECT seq, runtime FROM events WHERE seq IN ({ph})", seqs).fetchall()
    except Exception as e:
        log.warning(f"issue4846 attribution fallback event scan failed: {e}")
        return set()
    name_by_seq = {int(r[0]): (r[1] or "").strip() for r in ev_rows if r[1]}
    if not name_by_seq:
        return set()
    from src.domains.runtime.engine.instances import resolve_instance_id
    rid_by_name: dict[str, int] = {}
    out: set = set()
    for tid, seq in rows:
        _name = name_by_seq.get(int(seq or 0), "")
        if not _name:
            continue
        if _name not in rid_by_name:
            try:
                rid_by_name[_name] = int(resolve_instance_id(_name) or 0)
            except Exception:
                rid_by_name[_name] = 0
        if rid_by_name[_name] in rid_set:
            out.add(tid)
    return out


@router.get("/runtimes/{runtime_id}/tasks", operation_id="runtime_tasks_list", summary="List runtime tasks", description="Tasks of a device (front-end device view).")
def list_runtime_tasks(runtime_id: int, user: dict = Depends(require_no_session_token),
                             status: str = "",
                             limit: int = Query(50, ge=1, le=500, description="最多返回条数，1-500"),
                             repo: str = ""):
    """设备任务列表（M4 前端设备 [查看任务]）。

    Issue #4846：runtime_id=0 的终态任务按事件侧引擎归属兜底计入——
    no-progress 重派后未被认领、sweeper 收口 failed 的任务不再从设备视图消失。
    """
    clauses: list = []
    params: list = []
    with _domain_cursor("runtime") as c:
        fallback_ids = _terminal_task_ids_by_event_engine(c, [runtime_id], status)
        if fallback_ids:
            clauses.append(f"(runtime_id=? OR id IN ({','.join('?' * len(fallback_ids))}))")
            params.extend([runtime_id] + sorted(fallback_ids))
        else:
            clauses.append("runtime_id=?")
            params.append(runtime_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if repo:
            _base = repo.split(":", 1)[1] if ":" in repo else repo
            repo_key = f"gitcode:{_base}"
            _rk_list = [f"gitcode:{_base}", f"github:{_base}"]
            clauses.append(f"repo_key IN ({','.join('?' * len(_rk_list))})")
            params.extend(_rk_list)
        c.execute(f"SELECT id, repo_key, agent_type, skill, status, exit_code, result_text, created_at, started_at, completed_at, issue_id, event_seq FROM agent_tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                  params + [limit])
        return {"tasks": [
            {"id": r[0], "repo_key": r[1], "agent_type": r[2], "skill": r[3],
             "status": r[4], "exit_code": r[5], "result_text": (r[6] or "")[:200],
             "created_at": normalize_event_time(r[7]), "started_at": normalize_event_time(r[8]), "completed_at": normalize_event_time(r[9]),
             "issue_id": r[10] or "", "event_seq": r[11] or 0}
            for r in c.fetchall()
        ]}


@router.get("/runtimes/{runtime_id}/sessions", operation_id="runtime_sessions_list", summary="List runtime sessions", description="Engine sessions filtered by agent_tasks.runtime_id; only sessions with matching tasks are returned.")
def list_runtime_sessions(runtime_id: int, user: dict = Depends(require_no_session_token),
                                repo: str = ""):
    """引擎 session 列表。

    按 agent_tasks.runtime_id 过滤——同一个 session（repo+agent_type）的
    不同 task 可能在不同引擎上执行，因此不按 session.runtime_id 过滤，
    而是查所有 session 后按 task 的 runtime_id 过滤 tasks。
    只返回有匹配 task 的 session。
    """
    from src.kernel.session_manager import db, db_lock

    repo_clause = ""
    params: list = []
    if repo:
        _base = repo.split(":", 1)[1] if ":" in repo else repo
        _rk_list = [f"gitcode:{_base}", f"github:{_base}"]
        repo_clause = f" AND repo_key IN ({','.join('?' * len(_rk_list))})"
        params.extend(_rk_list)

    with _domain_cursor("runtime") as c:
        c.execute(
            f"SELECT id, agent_type, repo_key, status, skill, created_at, last_active_at, "
            f"runtime_session_id "
            f"FROM devops_agent_session WHERE 1=1{repo_clause} ORDER BY last_active_at DESC",
            params
        )
        sessions = []
        for r in c.fetchall():
            sid = r[0]
            agent_type = r[1] or ""
            repo_key_raw = r[2] or ""
            c.execute(
                "SELECT id, issue_id, event_seq, agent_type, status, exit_code, created_at, started_at "
                "FROM agent_tasks WHERE agent_session_id=? AND runtime_id=? "
                "AND status IN ('running','queued','dispatched') ORDER BY created_at DESC LIMIT 1",
                (sid, runtime_id)
            )
            current = None
            cr = c.fetchone()
            if cr:
                current = {
                    "id": cr[0], "issue_id": cr[1] or "", "event_seq": cr[2] or 0,
                    "agent_type": cr[3] or "", "status": cr[4] or "",
                    "created_at": normalize_event_time(cr[5]),
                    "started_at": normalize_event_time(cr[6]),
                }
            c.execute(
                "SELECT id, issue_id, event_seq, agent_type, status, exit_code, created_at, started_at, completed_at "
                "FROM agent_tasks WHERE agent_session_id=? AND runtime_id=? "
                "AND status IN ('completed','failed','cancelled') ORDER BY event_seq DESC LIMIT 20",
                (sid, runtime_id)
            )
            tasks = []
            for tr in c.fetchall():
                tasks.append({
                    "id": tr[0], "issue_id": tr[1] or "", "event_seq": tr[2] or 0,
                    "agent_type": tr[3] or "", "status": tr[4] or "",
                    "exit_code": tr[5], "created_at": normalize_event_time(tr[6]),
                    "started_at": normalize_event_time(tr[7]),
                    "completed_at": normalize_event_time(tr[8]),
                })
            if not current and not tasks:
                continue
            sessions.append({
                "id": sid,
                "agent_type": agent_type,
                "repo_key": repo_key_raw.split(":", 1)[1] if ":" in repo_key_raw else repo_key_raw,
                "status": "running" if current else "idle",
                "skill": r[4] or "",
                "created_at": normalize_event_time(r[5]),
                "last_active_at": normalize_event_time(r[6]),
                "runtime_session_id": r[7] or "",
                "current_task": current,
                "tasks": tasks,
            })
        return {"sessions": sessions, "total": len(sessions)}


@router.get("/credentials/{cid}/tasks", operation_id="runtime_credential_tasks", summary="Tasks aggregated by credential", description="Tasks aggregated by credential across all its engine instances.")
def list_credential_tasks(cid: int, user: dict = Depends(require_no_session_token),
                                status: str = "", limit: int = 50):
    """按凭据聚合任务（该凭据所有引擎实例的 agent_tasks，见 runtime-admin-two-view-design.md §4.3）。

    P7：聚合范围 = 该凭据下挂载的全部引擎，与设备视图（_build_runtime_devices）
    同一挂载口径（engine_mounts_to_credential，单一来源）：除 credential_id=cid
    的引擎外，还含本机直连引擎（credential_id=0）中 host_name（或本机 hostname）
    等于该凭据 device_name 的引擎——否则设备「查看任务」错误显示「暂无任务」。
    """
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine.instances import engine_mounts_to_credential
    with _domain_cursor("runtime") as c:
        c.execute("SELECT id FROM agent_runtimes WHERE credential_id=?", (cid,))
        rid_rows = c.fetchall()
        c.execute("SELECT device_name FROM runtime_credentials WHERE id=?", (cid,))
        dev_row = c.fetchone()
    rids = [r[0] for r in rid_rows]
    dev_name = (dev_row[0] or "") if dev_row else ""
    if (dev_name or "").strip():
        with _domain_cursor("runtime") as c:
            c.execute("SELECT id, host_name FROM agent_runtimes WHERE credential_id=0")
            local_rows = c.fetchall()
        rids.extend(rid for rid, hn in local_rows
                    if engine_mounts_to_credential(0, hn, dev_name))
    if not rids:
        return {"tasks": []}
    ph = ",".join("?" for _ in rids)
    with _domain_cursor("runtime") as c:
        fallback_ids = _terminal_task_ids_by_event_engine(c, rids, status)
        if fallback_ids:
            clauses = [f"(runtime_id IN ({ph}) OR id IN ({','.join('?' * len(fallback_ids))}))"]
            params = list(rids) + sorted(fallback_ids)
        else:
            clauses = [f"runtime_id IN ({ph})"]
            params = list(rids)
        if status:
            clauses.append("status=?")
            params.append(status)
        params.append(limit)
        c.execute(f"SELECT id, repo_key, agent_type, skill, status, exit_code, result_text, created_at, started_at, completed_at FROM agent_tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                  params)
        return {"tasks": [
            {"id": r[0], "repo_key": r[1], "agent_type": r[2], "skill": r[3],
             "status": r[4], "exit_code": r[5], "result_text": (r[6] or "")[:200],
             "created_at": normalize_event_time(r[7]), "started_at": normalize_event_time(r[8]), "completed_at": normalize_event_time(r[9])}
            for r in c.fetchall()
        ]}


def _server_url() -> str:
    try:
        from src.domains.mgmt.public import get_worker_connect_url
        return get_worker_connect_url()
    except Exception:
        return ""


@router.get("/install-pull")
def runtime_install_pull_script():
    """机器池 pull worker 一次性引导脚本（只读无敏感信息；--token 由 admin 生成命令
    传入，同 worker 一键安装命令形态）。

    [路由归属 2026-12-05] 挂 runtime 域（worker 进程）与 /install 同款所在地——
    曾挂在 mgmt install.py，被 nginx /api/runtime/ 通配兜底转 worker 时 404
    （bootstrap 第一条命令就炸，靠 nginx 精确路由打补丁）。挪过来让
    「路径前缀跟进程」自然成立，后续 install-pull 并入 install-worker.sh
    （spec 〇-8 合骨架批）时也不用再挪。
    注入默认 --server 用 server_base_url（nginx 入口，远程机器可达）——
    NOT get_worker_connect_url（常被配成 worker 进程直连口 127.0.0.1:8083，
    pull worker 装在别的机器上不可达，8080 e2e 实测踩过）。
    """
    from pathlib import Path
    from fastapi.responses import PlainTextResponse
    script_path = str(Path(__file__).resolve().parents[4] / "scripts" / "install-pull.sh")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "install script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read install script failed"})
    try:
        from src.domains.mgmt.public import get_server_base_url
        base = (get_server_base_url() or "").strip()
    except Exception:
        base = ""
    if base:
        content = content.replace('SERVER="https://grape.example.com"', f'SERVER="{base}"')
    return PlainTextResponse(content, media_type="text/plain")


@router.get("/install")
def runtime_install_script():
    """返回 Worker 一键安装脚本（只读，无敏感信息；token 由调用方以 --token 注入）。

    见 worker-server-delivery-design.md。用法：
      curl -sSL <server>/api/runtime/install | bash -s -- --token <rta_...>
    """
    from fastapi.responses import PlainTextResponse
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                               "scripts", "install-worker.sh")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "install script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read install script failed"})
    _base = _server_url()
    if _base:
        content = content.replace('SERVER="https://grape.example.com"', f'SERVER="{_base}"')
    return PlainTextResponse(content, media_type="text/plain")


@router.get("/install.ps1")
def runtime_install_script_ps1():
    """返回 Windows Worker PowerShell 一键安装脚本（只读，无敏感信息）。

    用法（Windows 设备上执行）：
      irm <server>/api/runtime/install.ps1 | iex
    或带参数：
      & ([scriptblock]::Create((irm <server>/api/runtime/install.ps1))) -Token <rta_...> -Server <server>

    BOM 策略（Issue #298 GBK 乱码复盘）：本端点不预置 UTF-8 BOM——
    字符串执行路径（irm | iex / [scriptblock]::Create）中 BOM 会被解码为
    U+FEFF 字符残留在脚本开头，导致 param() 解析失败（实测 2026-09-29）。
    写文件执行路径（_perform_upgrade 下载到临时 .ps1）由下载方补 BOM
    （agent.py 已有 startswith(bom) 检测），两场景互不干扰。
    GBK 防护靠脚本本体 ASCII 化日志 + charset=utf-8 响应头。
    """
    from fastapi.responses import PlainTextResponse
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                               "scripts", "install-worker.ps1")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "install script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read install script failed"})
    _base = _server_url()
    if _base:
        content = content.replace('$Server = "https://grape.example.com"', f'$Server = "{_base}"')
    return PlainTextResponse(content, media_type="text/plain; charset=utf-8")


@router.get("/start-worker.ps1")
def runtime_start_worker_script_ps1():
    """返回 Windows Worker 启动脚本 start-worker.ps1（只读）。

    供 install-worker.ps1 下载后写入文件，避免 here-string 转义问题。
    与 install.ps1 不同：本端点消费方是 irm -OutFile（写文件后 -File 执行），
    无字符串直传场景——预置 UTF-8 BOM 落盘后 PS5.1 可正确识别编码，
    中文注释不乱码。脚本本体含中文注释（60行），必须带 BOM。
    """
    from fastapi.responses import PlainTextResponse
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))),
                               "scripts", "start-worker.ps1")
    if not os.path.isfile(script_path):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "start-worker script not found"})
    try:
        with open(script_path, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        raise HTTPException(status_code=500, detail={"code": 500, "message": "read start-worker script failed"})
    body = b"\xef\xbb\xbf" + content.encode("utf-8")
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8")


@router.get("/install/latest")
def runtime_install_latest(credential_id: int = Depends(_require_credential)):
    """返回当前 Worker 代码版本号（rta_ 鉴权）。

    供 worker 启动自检（见 worker-server-delivery-design.md §2.4）。
    返回 worker_code_version（仅 git commit），与 heartbeat latest_version 一致。
    """
    from src.kernel.worker_package import worker_code_version
    return {"version": worker_code_version()}


@router.get("/grape-worker.tar.gz")
def runtime_worker_package_public():
    """公开下发 Worker 绿色安装包 tar.gz（无需鉴权）。

    包内仅含 worker 运行代码（无任何敏感信息，凭据由安装命令 --token 注入），
    供「凭据申请页一键安装命令」直接 curl 下载：
      curl -fsSL <server>/api/runtime/grape-worker.tar.gz -o grape-worker.tar.gz
    首次请求动态打包 + 缓存（代码变更自动重建，见 src/worker_package.py）。

    并发限制：同时下载不超过 PKG_DOWNLOAD_MAX_CONCURRENT（默认 3），
    超出返回 429 让 worker 重试。

    P2-D (Issue #357): When GRAPE_WORKER_NGINX_REDIRECT=1 is set, returns
    X-Accel-Redirect header so nginx serves the file directly (offloads API process).
    """
    global _pkg_download_count
    with _pkg_download_lock:
        if _pkg_download_count >= _PKG_DOWNLOAD_LIMIT:
            raise HTTPException(status_code=429, detail={"code": 429, "message": "too many concurrent downloads, retry later"})
        _pkg_download_count += 1
    try:
        from fastapi.responses import FileResponse, Response
        from src.kernel.worker_package import build_package
        try:
            pkg = build_package()
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"build worker package failed: {e}"})
        if not pkg or not os.path.isfile(pkg):
            raise HTTPException(status_code=500, detail={"code": 500, "message": "worker package not found"})
        if os.environ.get("GRAPE_WORKER_NGINX_REDIRECT", "").lower() in ("1", "true", "yes"):
            _nginx_path = pkg[1:] if pkg.startswith("/") else pkg
            return Response(
                headers={
                    "Content-Type": "application/gzip",
                    "Content-Disposition": f'attachment; filename="grape-worker.tar.gz"',
                    "X-Accel-Redirect": f"/_internal/{_nginx_path}",
                },
                status_code=200,
            )
        return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")
    finally:
        with _pkg_download_lock:
            _pkg_download_count -= 1


@router.get("/install/package")
def runtime_install_package(credential_id: int = Depends(_require_credential)):
    """下发 Worker 安装包 tar.gz（rta_ 鉴权，首次请求动态打包 + 缓存）。

    见 worker-server-delivery-design.md §2.1。用法（安装脚本内部调用）：
      curl -fsSL -H "Authorization: Bearer <rta_...>" <server>/api/runtime/install/package
    """
    from fastapi.responses import FileResponse
    from src.kernel.worker_package import build_package
    try:
        pkg = build_package()
    except Exception as e:
        raise HTTPException(status_code=500, detail={"code": 500, "message": f"build worker package failed: {e}"})
    if not pkg or not os.path.isfile(pkg):
        raise HTTPException(status_code=500, detail={"code": 500, "message": "worker package not found"})
    return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")




def engine_onboarding_repo_key(repo: str) -> str:
    """engine-onboarding 的 repo 匹配值：契约单一，只接受规范带前缀形态。

    - 带 provider 前缀（gitcode:owner/repo，即前端 currentRepo().repoKey，
      DB 直出）→ to_repo_key 归一后返回，SQL 等值匹配
    - 裸 owner/repo / 未知形态 → 返回空串（视为无仓库上下文，走全局保守判定），
      **不做前缀猜测**——查表定前缀（LIMIT 1 无序）在双平台同名仓库时命中
      不确定，是 IN 撒网问题的换皮；本端点是读取路径，调用方拿得到的始终是
      DB 直出的规范形态，裸形态输入在本语境不存在，防御它只会引入错误面。

    返回空串表示无仓库上下文。
    """
    raw = (repo or "").strip()
    if not raw or ":" not in raw:
        return ""
    from src.kernel.repo_key import to_repo_key
    return to_repo_key(raw)


@router.get("/engine-onboarding", operation_id="runtime_engine_onboarding",
            summary="Engine onboarding status for one-click deployments",
            description="Returns server_base_url (auto-healed via Host header), one-click worker install commands, "
                        "local engine discovery results, and registered remote engines. needs_worker=true when no "
                        "usable engine exists (only the default offline opencode record), guiding the user to attach "
                        "an engine machine via an rta_ credential instead of installing engines in-place.")
def runtime_engine_onboarding(repo: str = "", user: dict = Depends(require_org_member)):
    """一键部署引擎接入引导（编排入口，零新机制：全部复用既有凭据/安装/注册协议）。

    解决的问题：AI 一键部署 Grape 到平台沙箱（PATH 隔离）后，discover_backends
    扫不到任何引擎，引擎列表只剩默认 opencode 离线记录，用户无从知晓正确
    接入方式是「在装了引擎的机器上跑 worker 拿 rta_ 凭据注册」而非本地装引擎。

    可见性语义（对齐 dashboard.py 仓库级/全局分层惯例；repo 参数契约：只接受
    规范带前缀形态 gitcode:owner/repo，即前端 currentRepo().repoKey——裸形态
    视为无仓库上下文走全局判定，不做前缀猜测）：
    - 带 repo（仓库上下文）：global + 自己的 user-scope + 该 repo 的 worker
    - 不带 repo（全局引导页/横幅）：global + 自己的 user-scope

    返回：
    - server_base_url：get_server_base_url()（Host 头自愈后即为正确公网地址）
    - install_cmd_linux / install_cmd_windows：--server 已代入的一键安装命令
    - local_engines：discover_backends() 本机扫描（沙箱内通常全空）
    - remote_engines：agent_runtimes 在线引擎（按上述可见性过滤）
    - needs_worker：无任何可用引擎（本地全未装 且 可见远端零在线）时 true
    - degraded / engines_unavailable_reason：runtime 域读失败时置 true 并给出原因码
      （`query_failed` / `runtime_domain_unavailable`）；此时 needs_worker 语义不变，
      由前端依据 degraded 区分「确实无引擎」与「查询失败」，不做误引导。
    """
    from src.domains.mgmt.public import get_server_base_url
    from src.domains.runtime.engine.executor import discover_backends
    from src.kernel.repo_key import from_repo_key

    base = (get_server_base_url() or "").rstrip("/")
    local = discover_backends()
    remote = []
    _user_visible = []
    _user = user.get("username") or ""
    _uid = str(user.get("id") or "")
    _org_id = user.get("org_id", 0) or 0
    _rk = engine_onboarding_repo_key(repo or "")
    degraded = False
    degraded_reason = ""
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT ar.id, ar.name, ar.status, "
                "COALESCE(NULLIF(ar.host_name,''), ar.display_name, ar.name) AS device_name, "
                "ar.scope, ar.repo_key "
                "FROM agent_runtimes ar "
                "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                "WHERE ar.status='online' "
                "AND (ar.org_id=0 OR ar.org_id=?) "
                "AND (ar.scope='global' OR ar.owner_id=? OR LOWER(rc.owner_name)=LOWER(?)) "
                "ORDER BY ar.id",
                (_org_id, _uid, _user),
            )
            _cols = [d[0] for d in (c.description or [])]
            _all = [{k: row[i] for i, k in enumerate(_cols)} for row in (c.fetchall() or [])]
            _user_visible = _all
            if _rk:
                remote = [e for e in _all if e.get("scope") != "repo" or e.get("repo_key") == _rk]
            else:
                remote = [e for e in _all if e.get("scope") != "repo"]
    except Exception as e:
        degraded = True
        degraded_reason = "query_failed"
        _route = "unknown"
        try:
            _route = _dbreg.route_of("runtime")
        except _dbreg.DomainUnavailable:
            _route = "unavailable"
            degraded_reason = "runtime_domain_unavailable"
        except Exception as _re:  # noqa: BLE001 - 仅日志字段
            _route = f"unknown:{type(_re).__name__}"
        log.warning(
            f"engine-onboarding: agent_runtimes read degraded ({degraded_reason}) — "
            f"route={_route} target_db=runtime pid={os.getpid()} "
            f"host={_dbreg.host_label()}: {e}")

    local_usable = [e["name"] for e in local if e.get("installed")]
    needs_worker = not local_usable and not _user_visible
    return {
        "server_base_url": base,
        "install_cmd_linux": f"curl -fsSL {base}/api/runtime/install | bash -s -- --server {base} --token <rta_凭据>",
        "install_cmd_windows": f"irm {base}/api/runtime/install.ps1 | iex  # -Token <rta_凭据> -Server {base}",
        "credential_api": f"POST {base}/api/settings/runtime-credentials",
        "local_engines": local,
        "remote_engines": remote,
        "needs_worker": needs_worker,
        "degraded": degraded,
        "engines_unavailable_reason": degraded_reason,
    }


def _scan_engine_skills_detail(engine_name: str) -> list[dict]:
    """本机扫描指定 engine 的 skill 详情（description / 路径 / 文件数）。"""
    from src.domains.runtime.engine.agent import _scan_local_skills
    import os as _os

    all_skills = _scan_local_skills()
    engine_key = (engine_name or "").strip().lower()
    skill_names = []
    for entry in all_skills:
        if (entry.get("engine") or "").strip().lower() == engine_key:
            skill_names = entry.get("skills") or []
            break

    from src.domains.runtime.engine.os_adapter import engine_skill_dirs, extra_skill_dirs
    scan_dirs = list(engine_skill_dirs(engine_key))
    scan_dirs.extend(extra_skill_dirs())

    skill_details = []
    for sname in skill_names:
        detail = {"name": sname, "description": "", "path": "", "file_count": 0, "provider": engine_name}
        for base_dir in scan_dirs:
            p1 = _os.path.join(base_dir, sname)
            if _os.path.isfile(_os.path.join(p1, "SKILL.md")):
                detail["path"] = p1
                break
            if _os.path.isdir(base_dir):
                for cat in _os.listdir(base_dir):
                    p2 = _os.path.join(base_dir, cat, sname)
                    if _os.path.isfile(_os.path.join(p2, "SKILL.md")):
                        detail["path"] = p2
                        break
                if detail["path"]:
                    break
        if detail["path"]:
            try:
                with open(_os.path.join(detail["path"], "SKILL.md"), "r", encoding="utf-8") as f:
                    content = f.read()
                if content.startswith("---"):
                    end = content.find("---", 3)
                    if end > 0:
                        fm = content[3:end]
                        for line in fm.split("\n"):
                            if line.strip().startswith("description:"):
                                desc = line.split("description:", 1)[1].strip()
                                desc = desc.strip("\"'")
                                if desc:
                                    detail["description"] = desc[:200]
                                break
            except Exception:
                pass
            try:
                detail["file_count"] = sum(1 for _ in _os.walk(detail["path"]))
            except Exception:
                pass
        skill_details.append(detail)
    return skill_details


@router.post("/runtimes/{runtime_id}/refresh-skills", operation_id="runtime_refresh_skills", summary="Rescan runtime skills", description="Rescans an engine's local skills and returns the detail list. Local engines scan directly; remote workers set pending_skill_scan and report on the next claim.")
def runtime_refresh_skills(runtime_id: int, force: bool = False, user: dict = Depends(require_no_session_token)):
    """重新扫描指定 engine 的本地 skill 并返回详情列表。

    本机直连引擎（credential_id=0）：直接扫描本机目录，立即返回结果。
    远端 worker 引擎（credential_id>0）：标记 pending_skill_scan=1，
    worker 下次 claim 时收到 scan_request 指令，执行扫描后回报。
    前端需轮询本接口获取结果（返回 status=pending 时继续轮询）。
    """
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT name, credential_id, pending_skill_scan, skill_scan_result FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    engine_name, cred_id, pending, scan_result = row[0], row[1], row[2], row[3]

    if cred_id == 0:
        skill_details = _scan_engine_skills_detail(engine_name)
        _ls_json = json.dumps([s["name"] for s in skill_details], ensure_ascii=False)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET local_skills=?, skill_scan_result=?, pending_skill_scan=0 WHERE id=?",
                      (_ls_json, json.dumps(skill_details, ensure_ascii=False), runtime_id))
            db.commit()
        return {"skills": skill_details, "count": len(skill_details), "status": "done"}

    if pending:
        if scan_result:
            return {"skills": json.loads(scan_result), "count": len(json.loads(scan_result)),
                    "status": "done", "cached": True}
        return {"status": "pending", "skills": [], "count": 0}

    if scan_result and not force:
        _cached = json.loads(scan_result)
        return {"skills": _cached, "count": len(_cached), "status": "done", "cached": True}

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET pending_skill_scan=1, skill_scan_result='' WHERE id=?", (runtime_id,))
        db.commit()
    return {"status": "pending", "skills": [], "count": 0}


@router.post("/runtimes/{runtime_id}/skills-report")
def runtime_skills_report(runtime_id: int, body: dict, credential_id: int = Depends(_require_credential)):
    """worker 回报 skill 扫描结果。

    worker claim 时收到 scan_request → 执行扫描 → 调本接口回报。
    """
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("SELECT credential_id FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row or row[0] != credential_id:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "runtime not owned by credential"})

    skills = body.get("skills") or []
    skill_names = [s.get("name", "") for s in skills if s.get("name")]
    _ls_json = json.dumps(skill_names, ensure_ascii=False)
    _result_json = json.dumps(skills, ensure_ascii=False)

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_runtimes SET local_skills=?, skill_scan_result=?, pending_skill_scan=0 WHERE id=?",
                  (_ls_json, _result_json, runtime_id))
        db.commit()
    return {"status": "ok"}





def _apply_tag_rules(tags: list[str]) -> list[str]:
    """应用标签互斥规则。
    - 全能与其他互斥：有其他标签时去掉全能。
    - 6 个角色全选时自动替换为全能（Issue #3396：chat 进值域，5→6）。
    - 空标签集合被端点层拒绝（400 EMPTY_ROLE_TAGS：至少保留一个角色；A7 下空集
      等同 fail-closed，因此不允许用户把自己锁死）。
    """
    tag_set = set(tags)
    has_all = "all" in tag_set
    has_others = tag_set & AGENT_TAGS

    if has_all and has_others:
        tag_set.discard("all")
    elif has_others and len(has_others) == len(AGENT_TAGS):
        tag_set = {"all"}

    return sorted(tag_set)


@router.get("/runtimes/{runtime_id}/role-tags", operation_id="runtime_role_tags", summary="Runtime role tags", description="Role tags of an engine (web admin view).")
def get_runtime_tags(runtime_id: int, user: dict = Depends(require_no_session_token)):
    """返回 engine 的角色标签列表（web 管理视图；worker 取 tags 用 GET /runtimes/{id}/tags）。"""
    from src.kernel.session_manager import db, db_lock
    with _domain_cursor("runtime") as c:
        c.execute("SELECT agent_tags FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    return {"tags": json.loads(row[0]) if row[0] else []}


@router.put("/runtimes/{runtime_id}/tags", operation_id="runtime_tags_set", summary="Set role tags", description="Sets an engine's role tags (mutual-exclusion applied). engine_capabilities is the single source; agent_tags is the derived cache. Write permission is layered (Issue #3396, 2026-11-24): locally-attached engines (credential_id=0) accept any authenticated user; credential-backed engines accept only a platform admin, the credential owner, or an owner/admin of the credential's org; session_token is always 403. Tag values are domain-validated (400 INVALID_ROLE_TAGS) and empty tag sets are rejected (400 EMPTY_ROLE_TAGS, at least one role must remain).")
def set_runtime_tags(runtime_id: int, body: dict, request: Request,
                     user: dict = Depends(require_runtime_owner_or_admin)):
    """设置 engine 的角色标签。应用互斥规则后写入。

    以 engine_capabilities 为单一数据源，agent_tags 列为派生缓存。
    写入顺序：先写 engine_capabilities，再 sync_agent_tags 回写 agent_tags。
    写权限（Issue #3396 A5，2026-11-24 分层裁定）：
    - 本机直连（credential_id=0，主控机资产、与个人凭据无归属关系）→ 任意登录用户可改；
    - 凭据引擎（credential_id≠0）→ 仅平台管理员 / 凭据 owner 本人 /
      凭据所属 org 的 owner+admin 可改，仓库管理员与其他登录用户 403；
    - session_token（tk_）→ 403；目标 runtime 不存在 → 404。
    值域校验：值域外标签一律 400 INVALID_ROLE_TAGS，不写行、不改 flags
    （此前值域外标签会先删光真实角色行再插入 bogus，引擎从此不可调度）。
    非空校验：空标签集合一律 400 EMPTY_ROLE_TAGS，至少保留一个角色（空集在 A7 下 fail-closed）。
    """
    from datetime import datetime, timezone
    from src.domains.mgmt.public import sync_agent_tags
    _raw_tags = [str(t).strip().lower() for t in (body.get("tags") or []) if str(t).strip()]
    _allowed = {"all"} | set(AGENT_TAGS)
    _bad = sorted({t for t in _raw_tags if t not in _allowed})
    if _bad:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "INVALID_ROLE_TAGS",
            "message": f"无效的角色标签：{', '.join(_bad)}；允许的值为 all 或 {', '.join(sorted(AGENT_TAGS))}",
        })
    tags = _apply_tag_rules(_raw_tags)
    if not tags:
        raise HTTPException(status_code=400, detail={
            "code": 400,
            "error_code": "EMPTY_ROLE_TAGS",
            "message": "至少要保留一个角色（勾选「全能」或任一角色），不能全部取消——空角色会让该引擎对任何任务都不再可选",
        })
    now = datetime.now(timezone.utc).isoformat()
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag NOT LIKE '%:%'",
                  (runtime_id,))
        for tag in tags:
            try:
                c.execute(
                    "INSERT INTO engine_capabilities (runtime_id, tag, max_concurrent, priority, enabled, created_at, updated_at) "
                    "VALUES (?,?,1,50,1,?,?)",
                    (runtime_id, tag, now, now)
                )
            except Exception:
                pass
        c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (runtime_id,))
        sync_agent_tags(runtime_id)
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime tags set: rid={runtime_id} tags={tags} (engine_capabilities → agent_tags synced)")
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("engine_tag_change", operator_id=user.get("id") or 0,
                   ip=_client_ip(request),
                   detail={"runtime_id": runtime_id, "action": "set", "tags": list(tags),
                           "operator": user.get("username") or "",
                           "source": "runtime_tags_set"})
    except Exception as _ae:
        log.warning(f"Runtime tags audit failed: rid={runtime_id}: {_ae}")
    return {"tags": tags}


class BroadcastBody(BaseModel):
    enabled: bool = True


@router.put("/runtimes/{runtime_id}/broadcast", operation_id="runtime_broadcast_set", summary="Set broadcast participation", description="Sets whether an engine participates in the broadcast pool (Issue #5326). Enabled engines claim broadcast/tag pool tasks (agent_tasks.runtime_id=0); disabled engines stop claiming pool tasks but still receive task-level bound/directed work (runtime_id=<id>). Write permission is the same layered check as role-tag editing (require_runtime_owner_or_admin): locally-attached engines accept any authenticated user; credential-backed engines accept only a platform admin, the credential owner, or an owner/admin of the credential's org; session_token is always 403. Missing runtime -> 404, invalid runtime_id -> 400.")
def set_runtime_broadcast(runtime_id: int, body: BroadcastBody, request: Request,
                          user: dict = Depends(require_runtime_owner_or_admin)):
    """设置引擎级「是否参与广播」开关（默认开）。

    - 关闭后：`service.claim` 池分支与 `service.claim_by_tag` 不再认领池任务；
    - 任务级绑定/定向调度（`runtime_id=?`）不受影响；
    - 写权限与角色标签修改接口共用 `require_runtime_owner_or_admin`（tk_ 403、404 一致）。
    """
    _enabled = 1 if body.enabled else 0
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        c.execute("UPDATE agent_runtimes SET broadcast_enabled=? WHERE id=?",
                  (_enabled, runtime_id))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime broadcast set: rid={runtime_id} broadcast_enabled={_enabled}")
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("engine_broadcast_change", operator_id=user.get("id") or 0,
                   ip=_client_ip(request),
                   detail={"runtime_id": runtime_id, "action": "set",
                           "broadcast_enabled": _enabled,
                           "operator": user.get("username") or "",
                           "source": "runtime_broadcast_set"})
    except Exception as _ae:
        log.warning(f"Runtime broadcast audit failed: rid={runtime_id}: {_ae}")
    return {"runtime_id": runtime_id, "broadcast_enabled": _enabled}


class MaxConcurrentBody(BaseModel):
    max_concurrent: int = 20


@router.put("/runtimes/{runtime_id}/max-concurrent", operation_id="runtime_max_concurrent_set", summary="Set max concurrent", description="Sets the engine-level max concurrency.")
def set_runtime_max_concurrent(runtime_id: int, body: MaxConcurrentBody,
                                user: dict = Depends(require_no_session_token)):
    """设置引擎级最大并发数（方案一：并发纯引擎级，标签只做路由）。"""
    _require_runtime_admin(runtime_id, user)
    if body.max_concurrent < 1 or body.max_concurrent > 100:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "max_concurrent 必须在 1-100 之间"})
    with _runtime_cursor() as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        try:
            from src.domains.runtime.engine.sandbox_capacity import SOURCE_MANUAL as _SRC_MANUAL
            _has_src, _has_base = True, True
            try:
                from src.kernel.ddl_safety import table_columns as _tcols
                _cols = set(_tcols(c, "agent_runtimes") or [])
                _has_src = "max_concurrent_source" in _cols
                _has_base = "max_concurrent_base" in _cols
            except Exception:  # noqa: BLE001 - 探列失败按老库处理
                _has_src, _has_base = False, False
            if _has_src and _has_base:
                c.execute("UPDATE agent_runtimes SET max_concurrent=?, "
                          "max_concurrent_source=?, max_concurrent_base=0 WHERE id=?",
                          (body.max_concurrent, _SRC_MANUAL, runtime_id))
            elif _has_src:
                c.execute("UPDATE agent_runtimes SET max_concurrent=?, "
                          "max_concurrent_source=? WHERE id=?",
                          (body.max_concurrent, _SRC_MANUAL, runtime_id))
            else:
                c.execute("UPDATE agent_runtimes SET max_concurrent=? WHERE id=?",
                          (body.max_concurrent, runtime_id))
        except Exception as _e:  # noqa: BLE001 - 来源标记失败不阻塞人工设置
            log.warning(f"set max_concurrent source=manual failed for runtime {runtime_id}: {_e}")
            c.execute("UPDATE agent_runtimes SET max_concurrent=? WHERE id=?",
                      (body.max_concurrent, runtime_id))
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime max_concurrent set: rid={runtime_id} max_concurrent={body.max_concurrent}")
    return {"max_concurrent": body.max_concurrent}



@router.get("/scene-tags", operation_id="runtime_scene_tags_list", summary="List scene tags", description="All scenes and their available role tags for the scene picker: [{name, display_name, roles: [...]}].")
def list_scene_tags(user: dict = Depends(require_no_session_token)):
    """返回场景市场所有场景及其可用角色标签（供前端场景选择器使用）。

    返回格式：[{name, display_name, roles: ["vod","issue","coding","qa","sre"]}, ...]
    """
    from src.domains.mgmt.public import list_scene_market
    scenes, _ = list_scene_market(limit=0)
    result = []
    for s in scenes:
        nodes = json.loads(s.get("nodes_json") or "[]") if isinstance(s.get("nodes_json"), str) else (s.get("nodes_json") or [])
        roles = []
        for n in nodes:
            if isinstance(n, dict) and n.get("tag") and n["tag"] not in roles:
                roles.append(n["tag"])
        result.append({
            "name": s["name"],
            "display_name": s.get("display_name") or s["name"],
            "roles": roles,
        })
    return {"scenes": result}


@router.get("/runtimes/{runtime_id}/scene-tags", operation_id="runtime_scene_tags_get", summary="Runtime scene tags", description="Scene tags of an engine.")
def get_runtime_scene_tags(runtime_id: int, user: dict = Depends(require_no_session_token)):
    """返回引擎的场景标签列表。"""
    with _domain_cursor("runtime") as c:
        c.execute("SELECT scene_tags FROM agent_runtimes WHERE id=?", (runtime_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
    tags = json.loads(row[0]) if row[0] else ["default"]
    return {"scene_tags": tags}


class SceneTagsBody(BaseModel):
    scene_tags: list[str] = ["default"]


@router.put("/runtimes/{runtime_id}/scene-tags", operation_id="runtime_scene_tags_set", summary="Set runtime scene tags", description="Sets an engine's scene tags (metadata constraining selectable role tags).")
def set_runtime_scene_tags(runtime_id: int, body: SceneTagsBody,
                            user: dict = Depends(require_no_session_token)):
    """设置引擎的场景标签。

    场景标签是元数据，约束可选角色标签范围。
    保存时不修改角色标签——前端根据场景的可用角色自动过滤角色标签 checkbox。
    """
    _require_runtime_admin(runtime_id, user)
    tags = body.scene_tags or ["default"]
    seen = set()
    deduped = []
    for t in tags:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        row = c.execute("SELECT r.name, COALESCE(r.credential_id,0), COALESCE(r.scope,'global'), "
                        "COALESCE(r.engine_uid,''), COALESCE(rc.scope,''), COALESCE(r.runtime_info,'') "
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.id=?", (runtime_id,)).fetchone()
        c.execute("UPDATE agent_runtimes SET scene_tags=? WHERE id=?", (json.dumps(deduped, ensure_ascii=False), runtime_id))
        if row:
            from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags
            _cid = row[1] or 0
            _cred_scope = (row[4] or row[2] or "global") if _cid else (row[2] or "global")
            _et_c = ""
            try:
                _et_c = (json.loads(row[5] or "{}").get("engine_type") or "")
            except Exception:
                _et_c = ""
            sync_derived_agent_tags(c, runtime_id, row[0], _cred_scope, deduped, row[3] or "",
                                    engine_type=_et_c)
        db.commit()
    log.info(f"Runtime scene_tags set: rid={runtime_id} scene_tags={deduped} (derived tags synced)")
    return {"scene_tags": deduped}



class AliasBody(BaseModel):
    alias: str = ""


@router.put("/runtimes/{runtime_id}/alias", operation_id="runtime_alias_set", summary="Set runtime alias", description="Sets an engine alias; an empty string clears it.")
def set_runtime_alias(runtime_id: int, body: AliasBody,
                       user: dict = Depends(require_no_session_token)):
    """设置引擎别名。空字符串表示清除别名。"""
    _require_runtime_admin(runtime_id, user)
    alias = (body.alias or "").strip()
    if len(alias) > 64:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "alias 最长 64 字符"})
    with db_lock:
        c = db.cursor()
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={"code": 404, "message": "runtime not found"})
        c.execute("UPDATE agent_runtimes SET alias=? WHERE id=?", (alias, runtime_id))
        db.commit()
    log.info(f"Runtime alias set: rid={runtime_id} alias={alias!r}")
    return {"alias": alias}



def _relay_target() -> str:
    return (os.environ.get("OTLP_RELAY_TARGET") or "").strip()


_relay_warn_ts = 0.0
_relay_selfcheck_done = False


def _warn_relay_disabled() -> None:
    """未配置中继时每 10 分钟告警一次（worker 出口 5~20s 一批，逐条告警会刷屏）。"""
    global _relay_warn_ts
    now = datetime.now(timezone.utc).timestamp()
    if now - _relay_warn_ts < 600:
        return
    _relay_warn_ts = now
    log.warning("trace relay disabled: OTLP_RELAY_TARGET 未配置，worker trace 出口返回 "
                "503（仅影响 trace 上报，不影响业务）。该变量应为 LGTM 的 OTLP/HTTP "
                "基址且不含 /v1/traces（如 http://<lgtm-host>:4318），在进程环境变量 "
                "（.env / systemd EnvironmentFile）中配置后中继即启用。")


RELAY_DISABLED_HEADER = "X-Grape-Trace-Relay"

from fastapi.responses import Response as _RelayResponse

_RELAY_COUNTER_ANCHOR = "_grape_trace_relay_requests_total"


def _relay_counter():
    """取（或首次构造）中继结果 Counter —— 同一 registry 上始终只有一个实例。"""
    from src.domains.insight import public as _obs_public

    _relay_reg = _obs_public.prometheus_registry()
    _existing = getattr(_relay_reg, _RELAY_COUNTER_ANCHOR, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter as _PC

    _counter = _PC("grape_trace_relay_requests_total",
                   "Trace relay requests forwarded to LGTM",
                   ["status"], registry=_relay_reg)
    try:
        setattr(_relay_reg, _RELAY_COUNTER_ANCHOR, _counter)
    except Exception as _anchor_e:  # noqa: BLE001
        log.debug(f"trace relay counter anchor unavailable: "
                  f"{type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_relay_total = None
try:
    _relay_total = _relay_counter()
except Exception as _relay_metric_e:  # noqa: BLE001
    _relay_total = None
    log.warning(f"trace relay counter unavailable: "
                f"{type(_relay_metric_e).__name__}: {_relay_metric_e}")


def _relay_count(status: str) -> None:
    """中继结果打点（未注册/异常时静默，不影响请求路径）。

    Issue #3749：禁用态（未配 OTLP_RELAY_TARGET）同样按 status="503" 计数——
    配置缺失必须能被指标与告警捕获，而不是只靠人工翻日志。
    """
    if _relay_total is None:
        return
    try:
        _relay_total.labels(status=status).inc()
    except Exception:
        pass


def trace_relay_selfcheck() -> dict:
    """启动期一次中继自检（Issue #3749）：把「部署漏配」在启动阶段就说清楚。

    - `OTLP_RELAY_TARGET` 为空 → WARNING 一次（复用 `_warn_relay_disabled` 的限频文案，
      含变量名、503 语义与配置方式），并占用该 10 分钟窗口，请求期不再立刻重复刷；
    - 非空 → INFO 打印生效端点 `<target>/v1/traces`（与请求路径同口径）；若变量误带了
      `/v1/traces` 后缀 → 额外 WARNING：拼出的 `/v1/traces/v1/traces` 会被上游 404，
      `status="404"` 不命中 503 告警，等于静默失效。

    幂等：同一进程只输出一次；返回
    `{enabled, upstream, endpoint, misconfigured}` 便于启动日志/测试断言。
    """
    global _relay_selfcheck_done
    target = _relay_target()
    endpoint = (target.rstrip("/") + "/v1/traces") if target else ""
    misconfigured = bool(target) and target.rstrip("/").endswith("/v1/traces")
    info = {"enabled": bool(target),
            "upstream": target,
            "endpoint": endpoint,
            "misconfigured": misconfigured}
    if _relay_selfcheck_done:
        return info
    _relay_selfcheck_done = True
    if not target:
        _warn_relay_disabled()
    else:
        if misconfigured:
            log.warning(
                "[trace-relay] selfcheck: OTLP_RELAY_TARGET must be the OTLP/HTTP "
                "base endpoint without the /v1/traces suffix; got "
                f"{target!r}. Forwarded URL would be {endpoint}, which the upstream "
                "rejects (404) — status=\"404\" does not match the 503 alert, so "
                "the relay fails silently.")
        log.info(f"[trace-relay] selfcheck: enabled — forwarding to {endpoint}")
    return info


@router.post("/traces", operation_id="runtime_traces_relay",
             summary="Relay worker OTLP traces to LGTM",
             description="Transparently forwards worker OTLP/HTTP trace exports to the LGTM "
                         "OTLP endpoint (env OTLP_RELAY_TARGET). Workers authenticate with "
                         "their existing runtime token. Failures pass through the upstream "
                         "status; LGTM unreachability returns 502 (worker exporters retry/drop "
                         "asynchronously, zero business impact).")
async def runtime_traces_relay(request: Request,
                               credential_id: int = Depends(_require_credential)):
    target = _relay_target()
    if not target:
        _warn_relay_disabled()
        _relay_count("503")
        return _RelayResponse(status_code=503,
                              content='{"detail":"trace relay disabled"}',
                              media_type="application/json",
                              headers={RELAY_DISABLED_HEADER: "disabled"})
    _max_body = int(os.environ.get("GRAPE_TRACE_RELAY_MAX_BODY", str(2 * 1024 * 1024)))
    if int(request.headers.get("content-length") or 0) > _max_body:
        return _RelayResponse(status_code=413,
                              content='{"detail":"payload too large"}',
                              media_type="application/json")
    try:
        body = await request.body()
    except ClientDisconnect:
        _relay_count("client_disconnect")
        log.info("trace relay client disconnected before body read: "
                 f"request_id={request.scope.get('request_id') or '-'} "
                 f"content_length={request.headers.get('content-length') or '-'}")
        return _RelayResponse(status_code=204)
    if len(body) > _max_body:
        return _RelayResponse(status_code=413,
                              content='{"detail":"payload too large"}',
                              media_type="application/json")
    ctype = request.headers.get("content-type", "application/x-protobuf")
    cenc = request.headers.get("content-encoding", "")
    fwd_headers = {"Content-Type": ctype}
    if cenc:
        fwd_headers["Content-Encoding"] = cenc
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as hc:
            r = await hc.post(target.rstrip("/") + "/v1/traces",
                              content=body, headers=fwd_headers)
        _relay_count(str(r.status_code))
        return _RelayResponse(status_code=r.status_code, content=r.content,
                              media_type=r.headers.get("content-type", "application/x-protobuf"))
    except Exception as e:
        _relay_count("relay_unreachable")
        log.warning(f"trace relay unreachable: {type(e).__name__}")
        return _RelayResponse(status_code=502,
                              content='{"detail":"lgtm unreachable"}',
                              media_type="application/json")


@router.get("/whoami")
def runtime_whoami(cred: CredentialContext = Depends(_require_credential_ctx)):
    """凭据自述（rta 鉴权）——[同机多 cloud_worker spec §4.1]

    返回 token 对应的凭据身份 + 主控集群指纹。两类 worker（普通/cloud）共用的
    凭据自述入口：安装脚本据此派生实例目录/服务名/安装形态；cloud_worker 运行时
    据此做改名跟随与身份守护；升级链路据此恢复安装形态。

    credential_uid：凭据稳定键（UUIDv4，#646 语义）——安装脚本据此派生
    目录键（credential_uid 前 8 位，同机多 worker 单锚，跨主控天然不撞）。

    设计不变量：本响应永不包含凭证类字段（token/api_key）——泄露面为零。
    凭据吊销后本端点 401（安装脚本据此在第一步报"凭据无效或已吊销"）。
    """
    with _domain_cursor("runtime") as c:
        c.execute(
            "SELECT name, cred_type, platform, credential_uid FROM runtime_credentials WHERE id=? AND status='active'",
            (cred.id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=401, detail={"code": 401, "message": "runtime credential revoked or not found"})
    name, cred_type, platform = row[0] or "", (row[1] or "worker").lower(), (row[2] or "").lower()
    _cred_uid = ""
    try:
        _cred_uid = row[3] or ""
    except IndexError:
        _cred_uid = ""
    return {
        "credential_id": cred.id,
        "name": name,
        "cred_type": cred_type,
        "platform": platform,
        "scope": cred.scope,
        "credential_uid": _cred_uid,
    }



class SandboxStatusBody(BaseModel):
    issue_id: "int | str" = ""
    repo_key: str = ""
    sandbox_id: str = ""
    provider: str = ""
    state: str = ""
    agent_installed: int = 0
    template_id: str = ""
    template_name: str = ""
    engine_type: str = ""
    provider_id: "int | str" = ""
    error: str = ""   # [沙箱迁移] state=setup_failed 时的失败原因（建箱/引擎初始化异常）
    # Issue #5432：provider 显式生命周期事件（created/evicted/oom_killed/host_shutdown）；
    # 缺省时由 state 推导（running/creating → created，evicted/oom_killed/host_shutdown 同名）。
    event_type: str = ""
    event_seq: "int | str" = ""   # 可选：调用方已知事件序号时直接对齐，否则按 task 反查

    @field_validator("issue_id", "provider_id", mode="before")
    @classmethod
    def _normalize_id_to_str(cls, v):
        """把 int/str 形态统一成 str；None/空串归 ""，其它类型显式拒绝。"""
        if v is None:
            return ""
        if isinstance(v, str):
            return v
        if isinstance(v, bool):
            raise ValueError("must be a string or integer")
        if isinstance(v, int):
            return str(v)
        raise ValueError("must be a string or integer")


def _get_task_user_id(task_id: str) -> int:
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT user_id FROM agent_tasks WHERE task_id=?", (task_id,))
            row = c.fetchone()
            return int(row[0]) if row and row[0] else 0
    except Exception:
        return 0


def _get_task_repo_key(task_id: str) -> str:
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT repo_key FROM agent_tasks WHERE task_id=?", (task_id,))
            row = c.fetchone()
            return row[0] or "" if row else ""
    except Exception:
        return ""


def _check_task_access(task_id: str, cred: CredentialContext) -> int:
    """[沙箱迁移] BOLA 校验。global 放行，repo/user 校验后放行。

    核心原则：worker 认领了任务（claim_by_tag 已做 scope 过滤），
    后续操作（start/complete/fail/progress）必须放行，否则任务卡死。
    """
    if cred.scope == 'global':
        return _get_task_user_id(task_id)

    if cred.scope == 'repo':
        _task_repo = _get_task_repo_key(task_id)
        if cred.repo_key and _task_repo:
            try:
                from src.kernel.repo_key import from_repo_key
                _cred_norm = (from_repo_key(cred.repo_key) or cred.repo_key).strip()
                _task_norm = (from_repo_key(_task_repo) or _task_repo).strip()
            except Exception:
                _cred_norm, _task_norm = cred.repo_key.strip(), _task_repo.strip()
            if _cred_norm != _task_norm:
                raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        return _get_task_user_id(task_id)

    if cred.scope == 'user':
        _task_user_id = _get_task_user_id(task_id)
        try:
            _cred_user_id = int(cred.owner_id or 0)
        except (ValueError, TypeError):
            _cred_user_id = 0
        if _cred_user_id and _task_user_id and _cred_user_id != _task_user_id:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        return _task_user_id

    return _get_task_user_id(task_id)


@router.post("/tasks/{task_id}/sandbox-status")
def runtime_sandbox_status(task_id: str, body: SandboxStatusBody, cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] cloud_worker 上报沙箱创建/状态变更（无 DB，通过此端点写 grape_t_cloud_sandboxes 表）。

    - state=killed → UPDATE state='killed'（P2-14：不 DELETE，防 fire-and-forget 乱序复活）
    - 新沙箱创建 → 同 task_id 旧 running/creating 标 stale
    - INSERT OR IGNORE + UPDATE（killed 保护）
    """
    _task_user_id = _check_task_access(task_id, cred)
    _now = datetime.now(timezone.utc).isoformat()
    _created = False
    # 表 owner=runtime（configs/table_ownership.json）。本端点在 runtime 域进程内运行，
    # 写走进程主库即属主库，不做跨域写；读侧（列表/kill/计数）才需按域解析兜底历史落库。
    try:
        if body.state == 'killed':
            # 2026-12-07：killed 台账必须带 last_error——此前只改 state，
            # egress_blocked 的真因（哪个 URL/什么码）落库即丢，事件只剩一个词。
            # 事件采集放在锁外：与主线一致，写锁只圈台账写。
            with db_lock:
                c = db.cursor()
                c.execute(
                    "UPDATE grape_t_cloud_sandboxes SET state='killed', last_refresh_at=?, "
                    "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END "
                    "WHERE sandbox_id=?",
                    (_now, body.error or "", (body.error or "")[:300], body.sandbox_id),
                )
                db.commit()
            _record_lifecycle_event_safely(task_id, body, _now, created=False)
            return {"status": "ok"}
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET state='stale' "
                "WHERE task_id=? AND state IN ('running', 'creating') AND sandbox_id != ?",
                (task_id, body.sandbox_id))
            from src.kernel.sandbox_uid import new_row_uid as _nru_cs
            c.execute(
                "INSERT OR IGNORE INTO grape_t_cloud_sandboxes "
                "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, last_refresh_at, agent_installed, task_id, created_by, "
                "template_id, template_name, engine_type, last_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_nru_cs(), body.issue_id, body.repo_key, body.sandbox_id, body.provider,
                 body.provider_id or "",
                 body.state, _now, _now, body.agent_installed, task_id, _task_user_id or 0,
                 body.template_id, body.template_name, body.engine_type, body.error or ""),
            )
            _created = c.rowcount == 1
            # 模板/引擎快照列不随 UPDATE 覆盖（建箱时固化；老上报无值时补写）
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET provider=?, state=?, last_refresh_at=?, agent_installed=?, "
                "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                "template_name=CASE WHEN template_name='' THEN ? ELSE template_name END, "
                "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END, "
                "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END "
                "WHERE sandbox_id=? AND state != 'killed'",
                (body.provider, body.state, _now, body.agent_installed,
                 body.template_id, body.template_name, body.engine_type,
                 body.error or "", body.error or "", body.sandbox_id),
            )
            db.commit()
    except Exception as e:
        log.warning(f"sandbox-status write failed: {e}")
        return {"status": "error", "detail": str(e)}
    # Issue #5432：平台侧生命周期事件采集（在台账写成功后落，失败不阻断上报）。
    _record_lifecycle_event_safely(task_id, body, _now, created=_created)
    return {"status": "ok"}


def _record_lifecycle_event_safely(task_id: str, body, now: str, *, created: bool = False):
    """生命周期事件采集失败只留痕，不影响 sandbox-status 的状态上报结论。"""
    try:
        _record_sandbox_lifecycle_event(task_id, body, now, created=created)
    except Exception as e:  # noqa: BLE001 - 事件采集失败不得影响状态上报
        log.warning(f"sandbox-status lifecycle event record failed: {e}")


def _record_sandbox_lifecycle_event(task_id: str, body, now: str, *, created: bool = False):
    """把一次 sandbox-status 上报映射为平台侧生命周期事件（Issue #5432）。

    - 显式 ``body.event_type`` 优先；
    - 新建沙箱（INSERT 命中）或 state=creating/running → created；
    - state=evicted/oom_killed/host_shutdown → 同名事件；
    - 其余状态（killed/setup_failed/stale…）是主动操作或建箱失败，不是驱逐证据，不落事件。
    """
    from src.domains.runtime.agents.sandbox.lifecycle_events import (
        lifecycle_event_exists, normalize_event_type, record_sandbox_lifecycle_event)
    if not body.sandbox_id:
        return
    etype = normalize_event_type(body.event_type) if body.event_type else ""
    if not etype:
        state = str(body.state or "").strip().lower()
        if state in ("evicted", "oom_killed", "oomkilled", "host_shutdown"):
            etype = normalize_event_type(state)
        elif created or state in ("creating", "running"):
            etype = "created"
    if not etype:
        return
    # 库级唯一约束的读侧前置：重复上报不再解析 event_seq/provider_uid，也不做脱敏。
    if lifecycle_event_exists(sandbox_id=body.sandbox_id, event_type=etype):
        return
    _seq = body.event_seq
    if _seq in (None, ""):
        try:
            # agent_tasks 归 runtime（见 configs/table_ownership.json），读走域连接
            # 不直连进程库（三库拓扑下进程库未必是本域库，Issue #3527 口径）。
            rows = _fetch_across_domains(
                "SELECT event_seq FROM agent_tasks WHERE id=? LIMIT 1",
                (task_id,), ("runtime",))
            _seq = rows[0][0] if rows and rows[0][0] is not None else ""
        except Exception as e:  # noqa: BLE001 - event_seq 只作对齐增强，缺失不阻断采集
            log.warning(f"lifecycle event_seq lookup failed task_id={task_id}: {e}")
            _seq = ""
    _provider_uid = ""
    _provider_id = getattr(body, "provider_id", "") or ""
    if _provider_id:
        try:
            # provider 稳定键在 mgmt 域（provider_uid），经 owner public 取，不直读配置表。
            from src.domains.mgmt import public as _mg_prov
            _provider_uid = _mg_prov.sandbox_provider_uid(_provider_id)
        except Exception as e:  # noqa: BLE001 - uid 解析失败不阻断事件采集
            log.warning(
                f"lifecycle provider_uid lookup failed sandbox_id={body.sandbox_id} "
                f"provider_id={_provider_id}: {e}")
            _provider_uid = ""
    _detail = body.error or ""
    try:
        # F8：上报的 error 文本可能夹带 endpoint/凭据片段，入库前掩码（查询面可见）。
        from src.domains.runtime.engine.payload_guard import redact as _redact_detail
        _detail = _redact_detail(_detail)
    except Exception as e:  # noqa: BLE001 - 脱敏失败即丢弃原文：宁可无 detail 不落未脱敏的 provider 文本
        log.warning(
            f"lifecycle event redact failed, detail dropped "
            f"sandbox_id={body.sandbox_id}: {e}")
        _detail = ""
    record_sandbox_lifecycle_event(
        sandbox_id=body.sandbox_id, event_type=etype,
        provider_uid=_provider_uid,
        task_id=task_id, event_seq=_seq, detail=_detail,
        created_at=now)


def _fetch_across_domains(sql: str, params=(), domains=("runtime",)) -> list:
    """按域依次尝试执行一条只读 SQL，返回全部行。

    三库拓扑下同一张表在不同环境可能落在不同域（例：table_ownership 声明
    ``grape_t_cloud_sandboxes`` 归 runtime，而 beta 实际存在 grape_beta_mgmt）。
    只在「表不存在」（1146 / doesn't exist）时换下一个域重试；其余异常原样抛出，
    不静默降级成空列表（否则查询错误会被读成「没有数据」）。

    [A14 取代 #3527 语义 2026-11-28] 读桥（runtime→mgmt 1146 回退）退役：本 helper
    的调用面全部是 runtime owner 表（grape_t_cloud_sandboxes / agent_tasks /
    runtime_credentials，见 configs/table_ownership.json）。默认域收敛为
    ("runtime",) 单源——历史 mgmt 落库位置不再兜底读取（读 mgmt、写 runtime 的
    不一致窗口随读桥一并消除）。取代理由见 docs/issue-3527/a14-runtime-single-source.md。
    """
    from src.kernel.bulk_read import reader

    last = None
    for dom in domains:
        try:
            with reader(dom) as c:
                c.execute(sql, params)
                return c.fetchall() or []
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "1146" not in msg and "doesn't exist" not in msg:
                raise
            last = e
    if last is not None:
        raise last
    return []


def _fetch_across_domains_with_hit(sql: str, params=(), domains=("runtime",)) -> tuple:
    """同 _fetch_across_domains，但额外返回命中域：(rows, hit_domain)。

    [A14 取代 #3527 语义 2026-11-28] 域元组随读桥退役收敛为 ("runtime",) 单源：
    hit_domain 恒为 "runtime"。保留返回值形态是为最小化调用面改动；历史
    「写跟随读命中域」语义已被 runtime 单源写取代（见
    docs/issue-3527/a14-runtime-single-source.md）。
    """
    from src.kernel.bulk_read import reader

    last = None
    for dom in domains:
        try:
            with reader(dom) as c:
                c.execute(sql, params)
                rows = c.fetchall() or []
            return rows, dom
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "1146" not in msg and "doesn't exist" not in msg:
                raise
            last = e
    if last is not None:
        raise last
    return [], (domains[0] if domains else "")


def _mark_sandbox_killed_on_domain(domain: str, sandbox_id: str, now_iso: str) -> int:
    """在指定域写 kill 台账（state='killed'），返回 UPDATE rowcount。

    Issue #3527：写侧跟随读侧定位的域——
    - 该域有自有 DSN（三库拓扑）→ db_registry.new_connection 独立域连接
      （不复用进程级缓存连接，避免跨线程 InterfaceError；autocommit，用完即关）；
    - 域连接不可用（单库 / 视图期 / SQLite）→ 回落进程主库（与读侧 reader 的回落
      语义一致），持 db_lock 并 commit。
    表不存在（1146 / doesn't exist）按 0 行返回，交由调用方回退另一域；
    其余异常原样抛出，不静默。
    """
    from src.kernel import session_manager as _sm

    _sql = ("UPDATE grape_t_cloud_sandboxes SET state='killed', last_refresh_at=? "
            "WHERE sandbox_id=?")
    conn = None
    try:
        from src.kernel import db_registry as _dbreg
        conn = _dbreg.new_connection(domain, autocommit=True)
    except Exception:  # noqa: BLE001 - 无自有 DSN/连接失败按不可用处理，回落进程主库
        conn = None

    def _rowcount(cur) -> int:
        try:
            return int(cur.rowcount)
        except Exception:  # noqa: BLE001 - 无 rowcount 视为未确认更新，交由调用方回退
            return 0

    if conn is not None:
        c = None
        try:
            c = conn.cursor()
            c.execute(_sql, (now_iso, sandbox_id))
            return _rowcount(c)
        except Exception as e:  # noqa: BLE001
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    with _sm.db_lock:
        c = _sm.db.cursor()
        try:
            c.execute(_sql, (now_iso, sandbox_id))
            _sm.db.commit()
            return _rowcount(c)
        except Exception as e:  # noqa: BLE001
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


def _mark_sandbox_kill_failed_on_domain(domain: str, sandbox_id: str, now_iso: str,
                                        error: str = "") -> int:
    """在指定域回写强杀失败（state='kill_failed'，kill_attempts+1）。返回 rowcount。

    Issue #4453 S-C5：`kill_attempts` 此前全仓无写者（只有 DDL/列表读）——强杀失败分支
    `return {"status": "kill_failed"}` 前没有 UPDATE，台账行永久停留 creating/running，
    把凭据吊销门禁堵死。这里挂 #3527 同款写侧语义：跟随读侧命中的域，0 行回退另一域，
    单域连接不可用时回落进程主库。

    `kill_attempts = COALESCE(kill_attempts,0)+1`：SQLite/MySQL 同构，无需读再写。
    `kill_failed` 不在门禁计数集（creating/running）内，因此不再挡吊销。
    """
    from src.kernel import session_manager as _sm

    _sql = ("UPDATE grape_t_cloud_sandboxes SET state='kill_failed', last_refresh_at=?, "
            "kill_attempts=COALESCE(kill_attempts,0)+1, "
            "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END "
            "WHERE sandbox_id=?")
    conn = None
    try:
        from src.kernel import db_registry as _dbreg

        conn = _dbreg.new_connection(domain, autocommit=True)
    except Exception:  # noqa: BLE001 - 无自有 DSN/连接失败按不可用处理，回落进程主库
        conn = None

    def _rowcount(cur) -> int:
        try:
            return int(cur.rowcount)
        except Exception:  # noqa: BLE001 - 无 rowcount 视为未确认更新，交由调用方回退
            return 0

    def _args():
        _e = (error or "")[:200]
        return (now_iso, _e, _e, sandbox_id)

    if conn is not None:
        c = None
        try:
            c = conn.cursor()
            c.execute(_sql, _args())
            return _rowcount(c)
        except Exception as e:  # noqa: BLE001
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    with _sm.db_lock:
        c = _sm.db.cursor()
        try:
            c.execute(_sql, _args())
            _sm.db.commit()
            return _rowcount(c)
        except Exception as e:  # noqa: BLE001
            if "1146" in str(e) or "doesn't exist" in str(e):
                return 0
            raise
        finally:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass


def _write_kill_failed_runtime_only(sandbox_id: str, now_iso: str, error: str = "") -> int:
    """写 kill_failed 到 runtime owner 域（A11 收敛：不再回退写 mgmt）。

    ``grape_t_cloud_sandboxes`` 归 runtime（table_ownership.json）；写只落 owner 域，
    不因读侧 #3527 读桥命中历史 mgmt 行而把状态写进非 owner 库（那样会污染对账依据）。
    返回写入 rowcount（0=未写进去，调用方据此报可见告警）。
    """
    try:
        return _mark_sandbox_kill_failed_on_domain("runtime", sandbox_id, now_iso, error)
    except Exception as _e:  # noqa: BLE001 - 单域失败上抛，由调用方归因
        log.warning(f"kill_failed writeback on runtime failed for {sandbox_id}: {_e}")
        return 0


@router.get("/cloud-sandboxes", operation_id="runtime_cloud_sandboxes", summary="List cloud sandboxes",
            description="Lists all cloud sandboxes with state, provider, kill_attempts. Supports pagination, search, and filtering.")
def runtime_list_cloud_sandboxes(
    repo_key: str = "",
    provider: str = "",
    provider_id: str = "",
    state: str = "",
    q: str = "",
    page: int = 1,
    page_size: int = 20,
    user: dict = Depends(require_no_session_token),
):
    """[沙箱迁移] 列出云沙箱。只返回当前用户有权限的仓库的沙箱（BOLA 防越权）。"""
    from src.api.deps import check_repo_access


    extra_conditions = []
    extra_params = []
    q = (q or "").strip()
    if q:
        if q.startswith("t_"):
            extra_conditions.append("s.task_id = ?")
            extra_params.append(q)
        else:
            _q_rows = _fetch_across_domains("SELECT id FROM agent_tasks WHERE event_seq=?",
                                            (q,), ("runtime",))
            _q_task_ids = [r[0] for r in _q_rows if r[0]]
            if not _q_task_ids:
                return {"total": 0, "page": page, "page_size": page_size, "sandboxes": []}
            extra_conditions.append("s.task_id IN (" + ",".join(["?"] * len(_q_task_ids)) + ")")
            extra_params.extend(_q_task_ids)
    if provider:
        extra_conditions.append("s.provider=?")
        extra_params.append(provider)
    if provider_id:
        extra_conditions.append("s.provider_id=?")
        extra_params.append(provider_id)
    if state:
        extra_conditions.append("s.state=?")
        extra_params.append(state)
    extra_where = (" AND " + " AND ".join(extra_conditions)) if extra_conditions else ""
    _domains = ("runtime",)
    _sel = (
        "SELECT s.sandbox_id, s.issue_id, s.repo_key, s.provider, s.provider_id, s.state, "
        "s.agent_installed, s.kill_attempts, s.created_at, s.last_refresh_at, "
        "s.task_id, s.created_by, NULL, "
        "s.template_id, s.template_name, s.engine_type, s.last_error, "
        "NULL "
        "FROM grape_t_cloud_sandboxes s "
    )
    offset = (page - 1) * page_size
    if repo_key:
        check_repo_access(user, repo_key)
        params = [repo_key] + extra_params
        total = _fetch_across_domains(
            "SELECT COUNT(*) FROM grape_t_cloud_sandboxes s WHERE s.repo_key=?" + extra_where,
            tuple(params), _domains)[0][0]
        _rows = _fetch_across_domains(
            _sel + "WHERE s.repo_key=?" + extra_where + " ORDER BY s.created_at DESC LIMIT ? OFFSET ?",
            tuple(params + [page_size, offset]), _domains)
    else:
        _where = (" WHERE " + " AND ".join(extra_conditions)) if extra_conditions else ""
        total = _fetch_across_domains(
            "SELECT COUNT(*) FROM grape_t_cloud_sandboxes s" + _where,
            tuple(extra_params), _domains)[0][0]
        _rows = _fetch_across_domains(
            _sel + _where + " ORDER BY s.created_at DESC LIMIT ? OFFSET ?",
            tuple(extra_params + [page_size, offset]), _domains)

    _task_ids = [r[10] for r in _rows if r[10]]
    _cred_ids = [r[17] for r in _rows if r[17]]
    _t_map: dict = {}
    _cr_map: dict = {}
    if _task_ids:
        for _r in _fetch_across_domains(
                "SELECT t.id, t.event_seq, ar.name, ar.runtime_info "
                "FROM agent_tasks t LEFT JOIN agent_runtimes ar ON ar.id = t.runtime_id "
                "WHERE t.id IN (" + ",".join(["?"] * len(_task_ids)) + ")",
                tuple(_task_ids), ("runtime",)):
            _t_map[_r[0]] = {"event_seq": _r[1], "name": _r[2], "runtime_info": _r[3]}
    if _cred_ids:
        for _r in _fetch_across_domains(
                "SELECT id, name FROM runtime_credentials WHERE id IN ("
                + ",".join(["?"] * len(_cred_ids)) + ")",
                tuple(_cred_ids), ("runtime",)):
            _cr_map[_r[0]] = _r[1] or ""
    _u_map: dict = {}
    _pcred_map: dict = {}
    _owner_ids = [r[11] for r in _rows if r[11]]
    _prov_ids = [r[4] for r in _rows if r[4]]
    if _owner_ids or _prov_ids:
        from src.domains.mgmt import public as _mg_sb
        if _owner_ids:
            _u_map = _mg_sb.usernames_by_ids(_owner_ids)
        if _prov_ids:
            _pcred_map = _mg_sb.sandbox_provider_credential_ids(_prov_ids)

    def _p_ri(_raw):
        try:
            import json as _j
            _d = _j.loads(_raw or "{}")
            return _d if isinstance(_d, dict) else {}
        except Exception:
            return {}

    sandboxes = []
    for r in _rows:
        _t = _t_map.get(r[10]) or {}
        _ri = _p_ri(_t.get("runtime_info"))
        _ar_name = _t.get("name") or ""
        sandboxes.append({
            "sandbox_id": r[0], "issue_id": r[1], "repo_key": r[2],
            "provider": _cr_map.get(_pcred_map.get(r[4]) or r[17]) or r[3],
            "provider_id": r[4], "state": r[5], "agent_installed": bool(r[6]),
            "kill_attempts": r[7], "created_at": r[8], "last_refresh_at": r[9],
            "task_id": r[10], "created_by": r[11],
            "owner_name": (_u_map.get(r[11]) if _u_map else None) or r[12] or "",
            "event_seq": _t.get("event_seq"),
            "engine": ((r[15] or _ri.get("engine_type", "") or _ar_name.split(":")[0])
                       or _ar_name.split(":")[0]),
            "template_id": (r[13] or _ri.get("template_id", "")),
            "template_name": (r[14] or _ri.get("template_name", "")),
            "last_error": (r[16] or ""),
        })

    return {"total": total, "page": page, "page_size": page_size, "sandboxes": sandboxes}


@router.get("/sandbox-lifecycle-events", operation_id="runtime_sandbox_lifecycle_events",
            summary="List sandbox lifecycle events",
            description="Lists provider lifecycle events (created/evicted/oom_killed/"
                        "host_shutdown) by sandbox_id or task_id, with sandbox_id→task_id reverse lookup.")
def runtime_sandbox_lifecycle_events(
    sandbox_id: str = "",
    task_id: str = "",
    event_type: str = "",
    limit: int | None = None,
    user: dict = Depends(get_current_user_or_api_key),
):
    """Issue #5432：沙箱平台侧生命周期事件查询面（AC2 反查通道）。

    有 repo_key 归属的沙箱走 BOLA 校验，按 sandbox_id 查；无归属（如建箱即失败）
    或无台账行时 task_id 必填且必须可读，并且事件按该 task_id 收敛——传入任意
    可读 task_id 不能放大到别的任务在该沙箱下的事件。
    """
    from src.api.deps import check_repo_access
    from src.domains.runtime.agents.sandbox.lifecycle_events import (
        query_sandbox_lifecycle_events)

    sandbox_id = (sandbox_id or "").strip()
    task_id = (task_id or "").strip()
    if not sandbox_id and not task_id:
        raise HTTPException(status_code=400, detail={
            "code": 400, "message": "sandbox_id or task_id is required"})
    sandbox_owned = False
    if sandbox_id:
        rows = _fetch_across_domains(
            "SELECT repo_key FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
            (sandbox_id,), ("runtime",))
        repo_key = rows[0][0] if rows and rows[0][0] else ""
        if repo_key:
            check_repo_access(user, repo_key)
            sandbox_owned = True
        elif not task_id:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "sandbox not found"})
    if task_id:
        # 传了 task_id 就必须可读，且无归属沙箱的查询要按它收敛（见下）。
        rows = _fetch_across_domains(
            "SELECT repo_key FROM agent_tasks WHERE id=? LIMIT 1", (task_id,), ("runtime",))
        if not rows or not rows[0][0]:
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "task not found"})
        check_repo_access(user, rows[0][0])
    events = query_sandbox_lifecycle_events(
        sandbox_id=sandbox_id, task_id=("" if sandbox_owned else task_id),
        event_type=event_type, limit=limit)
    return {"total": len(events), "events": events}


@router.delete("/cloud-sandboxes/{sandbox_id}", operation_id="runtime_cloud_sandbox_kill",
               summary="Kill cloud sandbox", description="Force kill a cloud sandbox by sandbox_id.")
def runtime_kill_cloud_sandbox(sandbox_id: str, user: dict = Depends(require_no_session_token)):
    """[沙箱迁移] 强杀云沙箱。BOLA 校验后调 provider.kill_sandbox。"""
    from src.api.deps import check_repo_access
    _kill_rows, _hit_domain = _fetch_across_domains_with_hit(
        "SELECT provider, state, repo_key, provider_id "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,), ("runtime",))
    row = _kill_rows[0] if _kill_rows else None
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "sandbox not found"})
    _platform_key = ""
    if row[3]:
        try:
            from src.domains.mgmt import public as _mg_plat
            _platform_key = _mg_plat.sandbox_provider_platform(row[3])
        except Exception as _e:  # noqa: BLE001 - 补不到就回退 provider 列原文
            log.warning(f"kill cloud sandbox: platform lookup failed ({_e})")
    provider_name, state, sandbox_repo_key = _platform_key or row[0], row[1], row[2] or ""
    if sandbox_repo_key:
        check_repo_access(user, sandbox_repo_key)
    if state in ("killed", "kill_failed"):
        return {"status": "already_killed", "state": state}
    from src.domains.runtime.agents.sandbox.backends import default_registry
    registry = default_registry()
    factory = registry.get(provider_name)
    if not factory:
        raise HTTPException(status_code=500, detail={"code": 500, "message": f"provider '{provider_name}' not in registry"})
    try:
        provider = factory(None, None, None, None)
        if hasattr(provider, 'kill_sandbox'):
            success = provider.kill_sandbox(sandbox_id)
            if success:
                _now_iso = datetime.now(timezone.utc).isoformat()
                try:
                    _updated = _mark_sandbox_killed_on_domain("runtime", sandbox_id, _now_iso)
                except Exception as _e:  # noqa: BLE001
                    _updated = 0
                    log.warning(f"kill writeback to runtime failed for {sandbox_id}: {_e}")
                if not _updated:
                    _msg = (f"provider killed sandbox {sandbox_id} but ledger row "
                            f"update failed in runtime domain")
                    raise HTTPException(status_code=500, detail={"code": 500, "message": _msg})
                return {"status": "killed"}
            _now_fail = datetime.now(timezone.utc)
            _written = _write_kill_failed_runtime_only(
                sandbox_id, _now_fail.isoformat(),
                error="platform kill_sandbox returned failure")
            if not _written:
                log.warning(f"kill_failed writeback missed ledger row for {sandbox_id} "
                            f"(runtime domain)")
            return {"status": "kill_failed",
                    "kill_attempts_updated": bool(_written)}
        raise HTTPException(status_code=500, detail={"code": 500, "message": "provider has no kill_sandbox method"})
    except HTTPException:
        raise
    except Exception as e:
        log.warning(f"kill cloud sandbox {sandbox_id} failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})


@router.post("/tasks/{task_id}/proxy-token")
def runtime_issue_proxy_token(task_id: str, cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] cloud_worker 签发 proxy token（无 DB，通过 HTTP API 写 grape_t_task_proxy_tokens 表）。"""
    _check_task_access(task_id, cred)
    try:
        from src.domains.runtime.agents.sandbox.token import issue_proxy_token, TokenIssueError
        task = service.get_task(task_id)
        _backend = "opencode"
        if task:
            _rn = task.get("runtime_name") or ""
            if _rn:
                from src.domains.runtime.engine.agent import _backend_for_engine
                _backend = _backend_for_engine(_rn) or "opencode"
        token = issue_proxy_token(task_id, _backend)
        return {"token": token}
    except Exception as e:
        log.warning(f"proxy-token issue failed: {e}")
        return {"token": "", "error": str(e)}


@router.delete("/tasks/{task_id}/proxy-token")
def runtime_revoke_proxy_token(task_id: str, cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] cloud_worker 撤销 proxy token。"""
    _check_task_access(task_id, cred)
    try:
        from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
        revoke_proxy_token(task_id)
        return {"status": "ok"}
    except Exception as e:
        log.warning(f"proxy-token revoke failed: {e}")
        return {"status": "error", "detail": str(e)}


@router.get("/provider-configs", operation_id="runtime_provider_configs",
            summary="Dispatch provider configs to cloud_worker",
            description="Returns provider configs with decrypted api_key, scoped to the credential's own providers only. rta_ token can only see providers bound to itself (runtime_credential_id=cred id). v3: returns {providers: [...]} by provider_id.")
def runtime_provider_configs(cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] v3：下发 provider 配置给 cloud_worker（api_key 已解密为明文）。

    [安全修正·用户裁定] rta_ token 一律只能查自己关联的 Provider——
    按 runtime_credential_id=凭据id 过滤，无系统级全量信任。
    （历史：曾有 source==system 门禁，但凭据生成不写 source 列致默认
    'system' 全员放行，形同虚设——source 机制已随安全修正整体移除，
    凭据隔离由 runtime_credential_id 单一维度承担。）
    无凭据来源（cred_id=0）的 Provider 只能 WebUI 管理，不下发任何
    worker；老 worker 要用需将其关联到自己的凭据。
    """
    from src.kernel.crypto import decrypt
    providers = []
    from src.domains.mgmt import public as _mg_pv
    from src.kernel.bulk_read import reader
    _prov_rows = _mg_pv.sandbox_providers_by_credential(cred.id)
    with reader() as c:
        c.execute("SELECT name, scope, credential_uid FROM runtime_credentials WHERE id=?", (cred.id,))
        _rc_row = c.fetchone() or ("", "", "")
    _rc_name, _rc_scope, _rc_uid = _rc_row[0] or "", _rc_row[1] or "", _rc_row[2] or ""
    rows = [(p_[0], _rc_name, p_[1], p_[2], p_[3], p_[4], p_[5], _rc_scope, _rc_uid)
            for p_ in _prov_rows]
    for pid, name, platform, endpoint, api_key_enc, extra_json, max_sandboxes, credential_scope, _cred_uid in rows:
        try:
            extra = json.loads(extra_json) if extra_json else {}
            api_key = decrypt(api_key_enc) if api_key_enc else ""
            providers.append({
                "id": pid,
                "name": name or platform or "",
                "platform": platform or "",
                "endpoint": endpoint,
                "api_key": api_key,
                "extra_config": extra,
                "max_sandboxes": max_sandboxes or 10,
                "credential_scope": credential_scope or "",
                "credential_uid": _cred_uid or "",
            })
        except Exception as e:
            log.warning(f"provider-configs: parse failed for id={pid}: {e}")
    return {"providers": providers}


def _recent_capacity_rejections(provider_id: str) -> dict:
    """该 provider 的「认领容量拒绝」计数 + 窗口（进程内，Issue #4814 D）。

    QA 第 6 轮 M1（2026-12-02）：必须一并带出 ``window_sec``——仅 env 驱动窗口
    （无硬默认）后，``recent=0`` 可能是「窗口未配置（window_sec=0）」也可能是
    「真零拒绝」，读侧不带窗口无法判别，容量闸持续拒绝会被误读为无容量问题。
    """
    try:
        from src.domains.runtime.engine import sandbox_capacity as _sc
        _r = _sc.recent_rejections(provider_id) or {}
        return {"recent": int(_r.get("recent") or 0),
                "window_sec": float(_r.get("window_sec") or 0)}
    except Exception:  # noqa: BLE001 - 观测数据不可读不挡接口
        return {"recent": 0, "window_sec": 0}


def _recent_capacity_rejections_read(provider_id: str) -> dict:
    """响应字段视图：``{recent_capacity_rejections, reject_window_sec}``（单次读取）。"""
    _r = _recent_capacity_rejections(provider_id) or {}
    return {"recent_capacity_rejections": int(_r.get("recent") or 0),
            "reject_window_sec": float(_r.get("window_sec") or 0)}


@router.get("/provider-configs/{provider_id}/active-sandboxes",
            operation_id="runtime_provider_active_sandboxes",
            summary="Get active sandbox count for a provider",
            description="Returns active_count and max_sandboxes for throttling. System-scope credential only.")
def runtime_provider_active_sandboxes(provider_id: str, task_id: str = "",
                                      cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] v3 F4：查指定 Provider 的活跃沙箱数（流控校验用）。

    [安全修正] 与 provider-configs 同口径（用户裁定：rta_ 一律只查自己）——
    只能查自己凭据关联的 Provider。

    Issue #4814：口径与认领准入容量闸**同源**（``cloud_sandboxes_capacity_count``
    = 台账活性 + 在途认领占位），``max/enabled/缺行`` 经
    ``sandbox_provider_capacity_config`` 单点取（缺行 → max=0 → 两侧都 fail-open）。
    ``task_id`` 由执行层传入以**排除自身**：worker 预检时自己已 running、台账行尚未
    上报，不排除会把自己算成占位并把自己 throttle 回队。
    """
    from src.domains.mgmt.public import (sandbox_provider_capacity_config,
                                         sandbox_provider_owned_by)

    if not sandbox_provider_owned_by(provider_id, cred.id):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "provider not bound to this credential"})
    cfg = sandbox_provider_capacity_config(provider_id)
    max_sandboxes = int(cfg.get("max") or 0)
    active_count = 0
    inflight = 0
    try:
        from src.domains.runtime import public as _rt_active
        _has_task_id = bool(str(task_id or "").strip())
        _excl = [task_id] if _has_task_id else []
        if _has_task_id:
            active_count = int(_rt_active.cloud_sandboxes_capacity_count(
                [provider_id], exclude_task_ids=_excl) or 0)
        else:
            active_count = int(_rt_active.cloud_sandboxes_active_count(
                [provider_id]) or 0)
        inflight = int(_rt_active.cloud_sandbox_inflight_claims(
            [provider_id], exclude_task_ids=_excl) or 0)
    except Exception as _ae:  # noqa: BLE001 - 计数失败按 0 放行（不因台账不可读挡建箱）
        log.warning(f"active-sandboxes count failed for provider {provider_id}: {_ae}")
        active_count = 0
        inflight = 0
    return {"active_count": active_count, "max_sandboxes": max_sandboxes,
            "at_capacity": bool(cfg.get("configured") and cfg.get("enabled")
                                and max_sandboxes > 0 and active_count >= max_sandboxes),
            "configured": bool(cfg.get("configured")),
            "enabled": bool(cfg.get("enabled")),
            "inflight_claims": int(inflight),
            "excluded_task_id": str(task_id or ""),
            **_recent_capacity_rejections_read(provider_id)}


@router.get("/cloud-runtimes", operation_id="runtime_cloud_runtimes",
            summary="List existing cloud runtimes for this credential",
            description="Returns cloud runtimes for _refresh_templates orphan detection. System-scope credential only.")
def runtime_cloud_runtimes(cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] v3 R16：查当前 credential 下已有的 cloud 类型 runtime。"""
    runtimes = []
    from src.kernel.bulk_read import reader
    with reader() as c:
        c.execute(
            "SELECT name, version, healthy, installed, cli_path, provider, runtime_type, runtime_info "
            "FROM agent_runtimes WHERE credential_id=? AND runtime_type='cloud'",
            (cred.id,))
        for row in c.fetchall():
            runtimes.append({
                "name": row[0] or "", "version": row[1] or "", "healthy": bool(row[2]),
                "installed": bool(row[3]), "cli_path": row[4] or "",
                "provider": row[5] or "", "runtime_type": row[6] or "cloud",
                "runtime_info": row[7] or "{}",
            })
    return {"runtimes": runtimes}


@router.get("/whitelist", operation_id="runtime_whitelist",
            summary="Dispatch sandbox whitelist domains to worker",
            description="Returns the distinct sandbox whitelist domains owned by mgmt (via mgmt.public). Worker uses this to build NetworkProxy whitelist.")
def runtime_whitelist(cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] 下发沙箱白名单域名给 worker（worker 不直接查 DB）。"""
    from src.domains.mgmt import public as _mg_wl
    domains = [d for d in _mg_wl.engine_sandbox_whitelist_domains("*") if d]
    return {"domains": domains}


@router.get("/sandbox-paths", operation_id="runtime_sandbox_paths",
            summary="Dispatch sandbox paths to worker",
            description="Returns grape_t_engine_sandbox_paths for a given backend_name. Worker uses this to build bwrap mount paths.")
def runtime_sandbox_paths(backend_name: str = "",
                          cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] 下发沙箱路径配置给 worker。"""
    from src.domains.mgmt import public as _mg_paths
    paths = [{"path": p, "access": a} for p, a in _mg_paths.engine_sandbox_paths_of(backend_name)]
    return {"paths": paths}


@router.get("/skill-egress", operation_id="runtime_skill_egress",
            summary="Dispatch skill egress policy to worker",
            description="Returns content_hash + admin_policy + admin_exceptions for a skill. Worker uses this for PolicyEngine.")
def runtime_skill_egress(skill_name: str = "", skill_id: int = 0,
                         cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] 下发 skill egress 策略给 worker。"""
    result = {"content_hash": "", "admin_policy": "", "admin_exceptions": []}
    from src.kernel.bulk_read import reader
    with reader() as c:
        if skill_id:
            try:
                c.execute("SELECT content_hash_package FROM skill WHERE id=? AND is_active=1", (int(skill_id),))
                row = c.fetchone()
                if row:
                    result["content_hash"] = row[0] or ""
            except Exception:
                pass
        if skill_name:
            try:
                from src.domains.mgmt import public as _mg_eg
                _pol = _mg_eg.egress_policy_for_skill(skill_name) or _mg_eg.egress_policy_global()
                if _pol:
                    result["admin_policy"] = _pol
            except Exception:
                pass
        try:
            from src.domains.mgmt import public as _mg_exc
            for row in _mg_exc.egress_admin_exceptions():
                result["admin_exceptions"].append({
                    "host": row[0], "host_type": row[1], "ports": row[2],
                    "methods": row[3], "scope": row[4], "scope_target": row[5],
                    "skill_digest": row[6],
                })
        except Exception:
            pass
    return result


@router.get("/admin/sandbox/engines", operation_id="runtime_sandbox_engines",
            summary="查询引擎维度沙箱开关")
def get_engine_sandbox_config(user: dict = Depends(require_no_session_token)):
    """[沙箱迁移] 查询沙箱开关配置（全局 + 引擎维度，2e13b015d）。"""
    _global_on = True
    _engines = []
    try:
        from src.domains.mgmt import public as _mg_tg
        for _et, _on in _mg_tg.engine_sandbox_toggles():
            if _et == "global":
                _global_on = bool(_on)
            else:
                _engines.append({"engine_type": _et, "sandbox_on": bool(_on)})
    except Exception:
        _global_on = os.environ.get("GRAPE_AGENT_SANDBOX", "on").lower() in ("1", "true", "on", "yes")
    return {"global_sandbox_on": _global_on, "engines": _engines}



class SandboxProviderReportBody(BaseModel):
    """「生成沙箱凭据」一键安装的 cloud_worker 启动上报体。

    对接效果与普通 worker 的 register 对称：沙箱 worker 启动时把
    平台端点、API key、SSL 证书、模板列表上报上来，服务端 UPSERT
    Provider + 登记模板——用户装完即见沙箱页有数据，无需手工配。
    """
    platform: str = ""
    endpoint: str = ""
    api_key: str = ""
    ssl_cert: str = ""
    device_name: str = ""
    templates: list = []
    template_engines: list = []


@router.post("/sandbox-provider-report", operation_id="runtime_sandbox_provider_report",
             summary="Sandbox worker reports platform info (endpoint/SSL/templates)")
def sandbox_provider_report(body: SandboxProviderReportBody,
                            request: Request, credential_id: int = Depends(_require_credential)):
    """[沙箱迁移] 沙箱 worker 上报（幂等 UPSERT）。

    归属：凭据生成者（credential → runtime_credentials.owner_name/user）；
    级别：与凭据 scope 一致（repo→仓库级；user/global→用户级）。
    已有同 platform+scope+owner 的 Provider → 更新 endpoint/key/证书（保留 enabled）；
    无 → 创建（enabled=1）。
    模板列表非空时逐条 UPSERT（按 provider_id+template_id 唯一语义）。
    """
    from src.kernel.session_manager import db, db_lock
    from src.kernel.crypto import encrypt as _enc
    platform = (body.platform or "").strip()
    endpoint = (body.endpoint or "").strip()
    if not platform:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "platform 不能为空"})
    from src.domains.runtime.agents.sandbox.backends import get_cloud_registry
    _cloud = get_cloud_registry()
    if platform not in _cloud:
        raise HTTPException(status_code=400, detail={"code": 400, "message": f"未知平台: {platform}（支持: {', '.join(sorted(_cloud))}）"})

    _owner_name = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT owner_name FROM runtime_credentials WHERE id=?", (credential_id,))
            _row = c.fetchone()
        if _row:
            _owner_name = _row[0] or ""
    except Exception as _e:
        log.warning(f"sandbox report: credential lookup failed: {_e}")

    _extra = {"ssl_cert_content": body.ssl_cert} if body.ssl_cert else {}
    _extra_json = json.dumps(_extra, ensure_ascii=False)

    with db_lock:
        c = db.cursor()
        from src.domains.mgmt import public as _mg_pc
        row = _mg_pc.sandbox_provider_by_credential(credential_id) or None
        if row:
            pid, _old_key, _old_extra = row[0], row[1], (row[2] or "")
            _new_key = _enc(body.api_key) if body.api_key else _old_key
            try:
                _merged = json.loads(_old_extra) if _old_extra else {}
            except Exception:
                _merged = {}
            _merged.update(_extra)
            from src.domains.mgmt import public as _mg_pub
            _old_ep = _mg_pub.sandbox_provider_endpoint(pid)
            _mg_pub.update_sandbox_provider(
                pid, (endpoint or _old_ep), _new_key,
                json.dumps(_merged, ensure_ascii=False), _owner_name or "sandbox-worker")
        else:
            from src.kernel.sandbox_uid import new_row_uid as _nru_pc
            pid = _nru_pc()
            from src.domains.mgmt import public as _mg_pub_ins
            _mg_pub_ins.insert_sandbox_provider(
                pid, platform, endpoint, _enc(body.api_key) if body.api_key else "",
                _extra_json, 1, 10, _owner_name or "sandbox-worker", credential_id)
        _tpl_upserted = 0
        for t in (body.templates or []):
            if not isinstance(t, dict):
                continue
            _tid = (t.get("template_id") or "").strip()
            if not _tid:
                continue
            from src.domains.mgmt import public as _mg_pub_tpl
            if _mg_pub_tpl.sandbox_template_id(pid, _tid):
                continue
            from src.kernel.sandbox_uid import new_row_uid as _nru_tp
            _mg_pub_tpl.insert_sandbox_template(
                _nru_tp(), t.get("alias") or _tid, pid, _tid,
                t.get("alias") or "", t.get("description") or "", 1,
                _owner_name or "sandbox-worker", datetime.now(timezone.utc).isoformat())
            _tpl_upserted += 1
        _engines_bound = 0
        _now_iso = datetime.now(timezone.utc).isoformat()
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            _te_tid = (te.get("template_id") or "").strip()
            if not _te_tid:
                continue
            from src.domains.mgmt import public as _mg_pub_te
            _tr = _mg_pub_te.sandbox_template_row(pid, _te_tid)
            if not _tr:
                continue
            _tpl_db_id = _tr[0]
            _tpl_enabled = bool(_tr[1])
            if not _tpl_enabled:
                from src.domains.mgmt import public as _mg_pub_bd
                _mg_pub_bd.disable_sandbox_template_bindings(pid, _tpl_db_id, _now_iso)
                c.execute(
                    "UPDATE agent_runtimes SET status='offline', updated_at=? "
                    "WHERE runtime_type='cloud' AND provider_id=? AND template_id=?",
                    (_now_iso, str(pid), str(_tpl_db_id)))
                continue
            from src.domains.runtime.agents.sandbox.backends.engine_strategies import ENGINE_REGISTRY
            for eng in (te.get("engines") or []):
                if not isinstance(eng, dict):
                    continue
                _et = (eng.get("engine") or "").strip()
                if not _et or _et not in ENGINE_REGISTRY:
                    continue
                from src.domains.mgmt import public as _mg_pub_mh
                _manual_hits = _mg_pub_mh.count_manual_sandbox_bindings(pid, _et)
                if _manual_hits:
                    continue
                from src.domains.mgmt import public as _mg_pub_up
                _mg_pub_up.upsert_sandbox_template_binding(
                    pid, _et, _tpl_db_id, (eng.get("version") or "")[:64], _now_iso)
                _engines_bound += 1
                try:
                    c.execute(
                        "UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                        "probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                        "WHERE runtime_type='cloud' AND provider_id=? AND template_id=? "
                        "AND engine_type=?",
                        (_now_iso, str(pid), str(_tpl_db_id), _et))
                except Exception as _pe:
                    log.debug(f"sandbox provider report probe evidence update failed: {_pe}")
        db.commit()
    log.info(f"sandbox provider report: cred={credential_id} platform={platform} provider_id={pid} "
             f"templates={_tpl_upserted} engines_detected={_engines_bound} owner={_owner_name}")
    return {"provider_id": pid, "templates_upserted": _tpl_upserted,
            "engines_detected": _engines_bound, "status": "ok"}


class ContractGuardSignalBody(BaseModel):
    """Issue #2085（#1297 移植）：worker contract_guard 失败信号上报。

    outcome=degraded（检出 CLI 契约缓存退化/缺失）| rebuild_failed（从主控重建失败）；
    host/pid/ts 仅供服务端日志甄别（worker 侧 http_alert_sink 就地补充）。
    """
    outcome: str
    detail: str = ""
    host: str = ""
    pid: int = 0
    ts: float = 0


class RuntimeTagsProbeSignalBody(BaseModel):
    """Issue #4082：worker 标签探活失败信号（按 host/reason 计数）。

    reason 取值见 `RUNTIME_TAGS_PROBE_REASONS`（id_missing/unauthorized/not_found/no_tags/other，
    other = worker 归并的契约外失败如 HTTP 403/422）；契约外 reason 服务端按 unknown 兜底计数
    （不丢数、不告警）；host/pid/ts 仅供服务端日志甄别（worker sink 就地补充）；runtime_id/detail 只进日志。
    """
    host: str = ""
    reason: str
    runtime_id: str = ""
    consecutive: int = 0
    code: str = ""
    detail: str = ""
    scene: str = ""
    pid: int = 0
    ts: float = 0


@router.get("/platform-cards", operation_id="runtime_platform_cards")
def runtime_platform_cards(credential_id: int = Depends(_require_credential)):
    """Issue #3632：平台卡契约端点（worker/engine 进程取卡的唯一通道）。

    为什么需要这条端点：`grape_t_repo_platforms` 归 mgmt 域，而 worker 引擎进程
    的启动环境只有 `RUNTIME_TOKEN`（没有任何 `GRAPE_DSN_*`）。平台卡在它那里
    原先三条来源全断（本进程表被就绪门挡、configs/platforms 不随包发布、代码
    默认没有 gitee）→ worktree 解析不出 clone 地址 → 静默降级只读 → 任务
    "completed"却没有仓库。

    职责划分（都不在本路由里）：
      * 跨域取数 = `mgmt.get_repo_platform_cards` 契约（单点宿存，凭据列不出域）；
      * 响应整形 / 失败降级 = `card_contract.PlatformCardContractServer`；
      * worker 侧消费 / 回落策略 = `card_contract.PlatformCardContractClient`
        + `card_sources.ServerContractCardSource`。
    路由只做鉴权 + 委派。
    """
    from src.domains.runtime.vcs.card_contract import PlatformCardContractServer

    return PlatformCardContractServer().snapshot()


@router.post("/contract-guard/signal", operation_id="runtime_contract_guard_signal")
def runtime_contract_guard_signal(body: ContractGuardSignalBody,
                                  credential_id: int = Depends(_require_credential)):
    """Issue #2085（#1297 移植）：承接 worker contract_guard 失败信号 → observability 指标出口。

    worker 检出 CLI 契约缓存退化（outcome=degraded）或从主控重建失败
    （outcome=rebuild_failed）时上报，服务端计数
    grape_contract_guard_failures_total{outcome=...}，经 /metrics 暴露给
    deploy/alerts.yml 的 GrapeContractGuardFailed 规则。承接失败只记日志
    不报错（worker 侧另有本地兜底落点）。
    """
    from src.domains.insight.observability import (CONTRACT_GUARD_OUTCOMES,
                                                   record_contract_guard_failure)
    outcome = (body.outcome or "").strip().lower()
    if outcome not in CONTRACT_GUARD_OUTCOMES:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "invalid outcome"})
    try:
        record_contract_guard_failure(outcome, body.detail)
    except Exception as e:
        log.warning(f"contract guard signal record failed: {e}")
    if body.detail:
        log.info(f"contract guard signal: outcome={outcome} host={body.host or '?'}"
                 f" detail={body.detail[:200]}")
    return {"status": "ok"}


@router.post("/runtime-tags-probe/signal", operation_id="runtime_tags_probe_signal")
def runtime_tags_probe_signal(body: RuntimeTagsProbeSignalBody,
                              credential_id: int = Depends(_require_credential)):
    """Issue #4082：承接 worker 标签探活失败信号 → `grape_runtime_tags_probe_failure_total`。

    worker 侧（`runtime_id_guard.ProbeFailureReporter`）在连续 N 次探活失败后上报一次
    （防每轮刷爆），服务端按 host/reason 计数，`deploy/alerts.yml` 的
    `GrapeRuntimeTagsProbeFailing` 规则消费。承接失败只记日志不报错——告警链路故障
    不得影响 worker 探活主链路（worker 侧另有本地 JSONL 兜底落点）。

    PR #2066 审查 Optional ③：契约外 reason **不再 400**——与 `observability`
    「未知 reason 归 `unknown` 不丢数」口径统一（旧行为下新版本 worker 新增的 reason 会被
    HTTP 层拒绝，只剩本地 JSONL 兜底，指标直接缺数）。
    """
    from src.domains.insight.observability import (RUNTIME_TAGS_PROBE_REASONS,
                                                   record_runtime_tags_probe_failure)
    reason = (body.reason or "").strip().lower()
    try:
        record_runtime_tags_probe_failure(body.host, reason, body.detail)
    except Exception as e:
        log.warning(f"runtime tags probe signal record failed: {e}")
    if reason not in RUNTIME_TAGS_PROBE_REASONS:
        log.warning(f"runtime tags probe signal with reason outside the contract: "
                    f"reason={reason or '?'} host={body.host or '?'} — counted as 'unknown'")
    log.warning(f"runtime tags probe failure signal: host={body.host or '?'} reason={reason or '?'} "
                f"raw_detail={(body.detail or '')[:200]} "
                f"runtime_id={body.runtime_id or '-'} consecutive={body.consecutive} "
                f"scene={body.scene or '-'} code={body.code or '-'}")
    return {"status": "ok"}
