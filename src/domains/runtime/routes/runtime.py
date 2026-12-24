"""Runtime API 路由。

M2：任务状态轮询 / 取消（用户 token）。
M3：/api/runtime/* 协议端点（register/heartbeat/claim/report），仅 rta_ 凭据可过（D2 凭据隔离）。
见 agent-runtime-event-full-design.md §6 / tech-impl.md §3。
"""
from src.kernel.audit.decorators import audited

import asyncio, collections, contextlib, hashlib, json, os, threading, time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, NoReturn, Union
from fastapi import APIRouter, HTTPException, Depends, Request, Query
# trace 中继入口读 body 阶段客户端断连的显式收口（异常类型唯一来源=starlette）
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, create_model, field_validator, model_validator
from src.kernel.policy_metrics import POLICY_METRIC_KEYS
from src.api.deps import (require_admin, require_jwt_only, require_no_session_token,
                           require_no_session_token_or_admin,
                           require_org_member, require_runtime_owner_or_admin,
                           require_runtime_read, get_current_user_or_api_key)
from src.api.auth_caps import is_worker_or_api_key
from src.domains.runtime.engine.health import apply_runtime_state
from src.kernel.background import spawn_background
from src.kernel.config import log
from src.kernel.domain_db import cursor as _domain_cursor
from src.domains.runtime.engine import stale_uid as _stale_uid

from src.domains.runtime.routes.runtime_id_validation import RuntimeIdGuardRoute

# One-time degradation guard for policy node metrics: the metrics table is
# observability-only and must never fail a worker heartbeat when its migration
# is missing/broken.  Warn once per process, keep heartbeating.
_POLICY_NODE_METRICS_DEGRADED_WARNED = False

# 鉴权失败 IP 失败预算（>10/min → 429；>60/h → 短期封禁）
# + 拒绝日志按 IP 聚合节流（每 IP 每分钟最多 1 条摘要）；纯进程内实现，无迁移。
from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate

from src.kernel.time_utils import normalize_event_time
from src.kernel.session_manager import db, db_lock
from src.kernel.sandbox_states import (
    ABNORMAL_TERMINAL_SANDBOX_STATES, KILL_RETRY_SANDBOX_STATES, LIVE_SANDBOX_STATES,
)
from src.domains.runtime.engine import service
# 角色标签值域唯一来源 = engine_select.KNOWN_AGENT_ROLES（角色全集）。
# 本模块不再维护第二份字面量：两份不同步会让新角色被静默过滤/误折叠。
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES as AGENT_TAGS, _PRIO_GLOBAL
from src.domains.runtime.engine.role_caps import _DEFAULT_MAX_CONCURRENT
# （D）：探活间隔缺省/解析的单源（与 worker 周期探测、insight 循环共用），
# 新鲜窗口 = 2×本值。两份不同步（600 vs 1800）会让窗口短于探测周期， healthy
# 抖动复发；复审 F2：解析收敛到 probe_defaults，非法值三面一致回退告警。
from src.domains.runtime.engine.probe_defaults import resolve_probe_interval_seconds
# （A 档止血）：worker 端点按 task_id 取数的对象级归属校验
# （凭据 ↔ 任务 runtime/owner 双锚，fail-closed；详见 task_access.py 模块注释）。
from src.domains.runtime.task_access import (
    engine_visible, ensure_session_runtime_read, ensure_task_access,
    ensure_task_user_access, load_user_visibility, task_visible,
)
# 复审：spawn_failed 独立计数兜底阈值——连续 N 次 spawn_failed（资源类
# 环境故障长期不恢复）后心跳降级 healthy=0 并在 probe_error 附修复指引；
from src.domains.runtime.engine.health import apply_runtime_state, parse_dt

_PROBE_SPAWN_FAIL_TRIP = max(1, int(os.environ.get("RUNTIME_PROBE_SPAWN_FAIL_TRIP", "50")))

# 复审（Optional）：runtime_id=0 终态任务兜底以最近 N 条为候选上限，
# 避免历史任务累积后 id IN (...) 触达 SQL 变量上限或拖慢列表接口。
# 数值出处（审查 F2，2026-12-02）：500 为**保守工程缺省**——低于
# SQLite 默认 999 SQL 变量上限且对「无主终态任务归因」的命中率在 现场
# 观测中已足够；env 可调（RUNTIME_ATTRIBUTION_FALLBACK_LIMIT）便于存量超大的
# 环境放宽。精确值登记为待测量项（TODO-measure：按 runtime_id=0 终态任务的
# 时间分布回溯窗口定值，勿凭直觉调整）。
try:
    # CS3-08（QA 双轨第 21 轮 Required）：坏 env 值（如 "500s"）不得炸模块 import
    # ——本模块是路由链依赖，炸了整个 runtime 路由不可用。与 sandbox_capacity / service 容量 env
    # 同口径：回落缺省 500 并留 warning（出处同上： F2 保守
    # 工程缺省，坏值不改变语义，仅可见性降级）。
    _FALLBACK_TASK_SCAN_LIMIT = max(1, int(os.environ.get("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT", "500")))
except (TypeError, ValueError):
    _FALLBACK_TASK_SCAN_LIMIT = 500
    log.warning("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT bad value %r, fallback to 500",
                os.environ.get("RUNTIME_ATTRIBUTION_FALLBACK_LIMIT"))

from src.kernel import db_registry as _dbreg


_ENV_VIS_MAX_KEYS = 40
# 上报里键序不可控：截断前必须先保住判据字段（否则垃圾键会把 verdict 挤出 JSON）
_ENV_VIS_KEEP_KEYS = ("verdict", "backend", "channel", "channel_ok", "ready", "at", "missing", "extra")
_ENV_VIS_MAX_STR = 200
_ENV_VIS_MAX_LIST_ITEMS = 20   # 内层列表 clamp（与 MAX_KEYS 同族防御）
_ENV_VIS_MAX_ITEM_LEN = 60     # 内层单项字符串 clamp


def _coerce_env_vis_value(v):
    if isinstance(v, (bool, int, float)) or v is None:
        return v
    if isinstance(v, str):
        return v[:_ENV_VIS_MAX_STR]
    if isinstance(v, (list, tuple)):
        return [str(i)[:_ENV_VIS_MAX_ITEM_LEN] for i in list(v)[:_ENV_VIS_MAX_LIST_ITEMS]]
    return str(v)[:_ENV_VIS_MAX_STR]


def _shrink_env_visibility(ev: dict) -> dict:
    """Issue #6562：把上报的 env_visibility 裁剪成可控大小再序列化。

    直接对 ``json.dumps(...)`` 切片会切出非法 JSON（落库后解析失败 → 门禁读到
    垃圾值）。这里保留标量字段、限制键数与字符串长度，序列化永远合法。

    先保关键字段（``verdict``/``backend``/``channel``/``ready``/``at`` 等），再按
    原顺序补其余键：worker 上报里键的顺序不受控，若只按插入顺序截断，前 40 个
    垃圾键就能把 ``verdict`` 挤出 JSON——闸门读的是独立列不受影响，但人工排查、
    消费者脚本和后续基于 JSON 的判据会看到“没有结论”。
    """
    ev = ev or {}
    out: dict = {}
    for _k in _ENV_VIS_KEEP_KEYS:
        if _k in ev:
            out[_k] = _coerce_env_vis_value(ev[_k])
    for k, v in ev.items():
        if k in out:
            continue
        if len(out) >= _ENV_VIS_MAX_KEYS:
            break
        out[k] = _coerce_env_vis_value(v)
    return out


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
    from src.kernel import session_manager as _sm
    with _sm.db_lock:
        yield _sm.db.cursor()

def _register_healthy_guard(c, rid: int, reported: bool) -> int:
    """Issue #700：register 降级守卫——已 healthy 且探活新鲜的行不被瞬时探测打回 0。

    震荡根因：worker re-register（每 300s）用 ACP 握手探测（15s 总闸）判
    healthy，Windows 冷启动易超时 → 上报 False；而心跳探活（每 1800s，Issue #6187
    起）真跑 ACP 成功后把 healthy 升回 1。两写入源打架导致 healthy 大部分时间为 0。

    守卫规则（仅作用于 UPDATE 分支的 1→0 方向）：
    - DB 行 healthy=1 且 probe_status='ok' 且 probe_last 距今 ≤ 新鲜窗口
      （默认 2×RUNTIME_PROBE_INTERVAL=3600s，env RUNTIME_PROBE_INTERVAL 可调）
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
        # 仅剩「当前 healthy=1、上报 False」的降级方向需要守卫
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
        # 守卫自身异常绝不阻塞注册主链路（保守：按上报值）
        log.warning(f"register healthy-guard failed (runtime={rid}): {_ge}")
        return 1 if reported else 0


# 角色值域唯一来源：文件头部的 AGENT_TAGS（= engine_select.KNOWN_AGENT_ROLES 别名）。
# 播种在调用期取值，本模块不再维护第二份字面量——两份不同步会让新角色被静默过滤。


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
        # QA 第 6 轮 Required：存在性判定不得只看 enabled=1——「只剩显式停用的角色行」
        # 会被当成「没配过」而复活（违反 spec A8c/PR §4「停用行一律不覆盖、不重开」）。
        # 唯一允许改写的状态 = 仅有一条 enabled=1 的自动 'all'（声明即收窄，原语义）；
        # 其余任何角色行状态（含停用行、含非 all 行）一律返回 [] 交 ensure_role_caps 判定。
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

# Worker 包下载并发限制（防止多 worker 同时下载占满带宽）
_PKG_DOWNLOAD_LIMIT = int(os.environ.get("PKG_DOWNLOAD_MAX_CONCURRENT", "5"))
_pkg_download_count = 0
_pkg_download_lock = threading.Lock()


# ===== rta_ 凭据认证中间件（M3，D2 凭据隔离）=====
# 凭据拒绝可观测——被撤权凭据的重注册风暴（生产实测单引擎 24h 1,190 条
# 也没有任何聚合告警。这里两件事：
# 1. 拒绝日志补齐可对表字段：token hash 前 8 位（可对 runtime_credentials.token_hash）、
# UA、请求体可获取的 device_name/engine 名/runtime_ids、凭据候选诊断
# （该 hash 是否曾有行、是否已吊销；吊销行带出候选凭据与引擎行）；
# 2. 按 (ip, hash8) 滑动窗口聚合：窗口内达阈值发**一条**聚合 ERROR（每 key
# 每窗口至多一条，不逐条刷屏）+ Prometheus 计数器，alerts.yml 消费。

_CRED_REJECT_STATE: dict = {}
_CRED_REJECT_LOCK = threading.Lock()
_CRED_REJECT_LAST_PRUNE = 0.0
_CRED_REJECT_METRICS = None
_CRED_REJECT_METRICS_LOCK = threading.Lock()
# 指标标签基数上限：ip 归一为网段、hash8 归一为固定桶后仍可能有海量来源 IP，
# 超出上限的新标签组合统一记到 overflow 哨兵，保证时序基数有界（防未认证请求打爆）。
# 并按告警窗口回收：窗口内无事件的组合可被新组合替换，容量上限仍在。
# 只 pop 字典会让 `/metrics` 时序与进程内存随组合轮换线性增长（实测 dict=500、
# registry child=19,999），不变量是「暴露时序集合 ≡ 字典」。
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
        # 空表无需淘汰；同时把摊还时间戳对齐到「现在」，避免空转期后的一次大扫。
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
        # 位置参数按注册时的标签顺序（ip_bucket, hash_bucket, diag）：`remove()` 的契约
        # 是 `remove(*labelvalues)`（prometheus_client 0.26 实证），不接受关键字，
        # 传 kwargs 会 TypeError 被下面的兜底吞掉 → child 不删、基数照旧无界。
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
            # 新 key 前先淘汰过期/超量 key：未认证来源可无限构造 (ip,hash8)，
            # 状态表与单 key deque 都必须有界（deque 仅保留计数所需点数）。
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
    # 凭据校验是每个上报请求的必经读（心跳/上报每秒几十次），挂在全局 db_lock 上
    # 等于把鉴权整体串行化；凭据读与写路径无先后依赖，走锁外线程本地只读连接，
    # 既不拿 db_lock 也不每次新建连接。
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
    # 拒绝日志字段——不可逆指纹替代明文前缀（），并补
    # path / method / cred_id / status / reason 以区分被拒动作与凭据失效态。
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
        # 台账/采样键与 的 IP 归一同源（可信 peer / 受信反代 XFF）：
        # 伪造或轮换 XFF 不能拆散维度（复审口径）。
        ip_log = clean_runtime_credential_ip(ip_log)
        _path = clean_runtime_credential_path(_path)
        fp = token_fingerprint(token) if token else "none"
        _record = record_runtime_credential_reject
    except Exception as _ie:  # noqa: BLE001 - 诊断不可用不改变 401 语义
        log.debug(f"runtime credential reject diagnostics unavailable: {_ie}")
    fields = _credential_reject_fields(request, token, hash8, row, diag_override)
    # 预算摘要的凭据维度同样只用不可逆指纹（/ 验收）：
    # 明文前缀即使只有 10 字符也是凭据材料，429/封禁摘要不得重新落一份。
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
    # 短期封禁期内直接 429（不计数，避免封禁被持续重试无限续期）
    _banned = auth_failure_gate.check_banned(ip)
    if _banned:
        raise _auth_throttled_exc(_banned)
    if not token:
        # 匿名探测（无 Authorization 头）不是凭据失效：只留 debug，不计数、不落台账。
        try:
            log.debug(f"runtime credential rejected: anonymous request ip={_client_ip(request)}")
        except Exception:  # noqa: BLE001 - 日志失败不得影响 401
            pass
        raise HTTPException(status_code=401,
                            detail={"code": 401, "message": "invalid runtime credential"})
    if not token.startswith("rta_"):
        # 前缀错误（扫描/风暴）此前完全不留痕：并入同一套拒绝留痕（hash 位固定 badprefix，
        # 不拿任意字符串当 hash 标签，避免指标/聚合键无界）。
        _reject_credential(request, ip, token, None, "badprefix", "bad_prefix",
                           {"code": 401, "message": "invalid runtime credential"})
    h = hashlib.sha256(token.encode()).hexdigest()
    row = _credential_row_by_hash(h)
    if row and (row[3] or "") == "active":
        return row[0]
    # 凭据校验失败要留痕（：字段可对表定位 + 聚合告警，见 `_reject_credential`）。
    # 诊断复用上面这一行的查询结果，不再按 hash 重复查凭据行。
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
        # 匿名探测不是凭据失效：只留 debug，不入预算、不落台账。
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
        # 三库拓扑：user_accounts 归 mgmt，不能 JOIN（JOIN 要求同库）。
        # 先读本域凭据行，再按 username 通过 mgmt public 解析数值 owner id。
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
        # 二次探测只在 401 分支：区分「凭据被吊销（行还在）」与「凭据根本不存在」，
        # 供拒绝日志与台账填 cred_id/status（活跃路径零额外查询）。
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
    # Worker 进程身份（register/heartbeat 同源）。旧 worker 不传 →
    # 回退 device_name 作实例键，行为不变。
    instance_id: str = ""
    host_name: str = ""
    workdir: str = ""
    pid: int = 0


class RuntimeInfo(BaseModel):
    name: str
    version: str = ""
    healthy: bool = True


class LogLineBody(BaseModel):
    ts: str = ""
    level: str = ""
    message: str = ""
    # Issue #6492：worker 侧逐行打标（执行上下文 log_context 绑定的 task_id /
    # runtime_id）。可选字段：旧 worker 不带 → 空/0，落库语义与现状一致。
    task_id: str = ""
    runtime_id: int = 0


class _HeartbeatBodyBase(BaseModel):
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
    # 节点级磁盘容量（可用/总量/inode）。整数绝对值，缺省 None =
    # 本次心跳未上报（旧 worker / 最小在线态心跳），服务端不得覆盖已有真实值。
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
    # 缺省 None = 本次心跳没上报（最小在线态心跳不携带指标），不覆盖旧值；
    # 默认 0 会被每 15~20s 的最小心跳刷掉 janitor 累计量（同 cpu/mem 的「全 0 抖动」根因）。
    tmp_janitor_removed_items_total: int | None = None
    tmp_janitor_removed_bytes_total: float | None = None
    # 会话临时根空间预检累计量（回退/高占用/启动前阻断）。None=本次心跳
    # 未上报，不覆盖旧值（同 ）。
    session_tmpdir_space_fallback_total: int | None = None
    session_tmpdir_high_usage_total: int | None = None
    session_tmpdir_unavailable_total: int | None = None
    # （第 4 轮复审 F1）：codearts per-task 数据目录残留
    # （最近一轮 sweeper 扫描值）。None=本次心跳没上报，不覆盖旧值（口径同 ）。
    codearts_tasks_residual_dirs: int | None = None
    codearts_tasks_residual_bytes: float | None = None
    opencode_state_db_bytes: float | None = None
    opencode_state_db_wal_bytes: float | None = None
    opencode_state_db_total_bytes: float | None = None
    opencode_state_db_growth_bytes: float | None = None
    opencode_state_db_cleanup_counts: str | None = None
    opencode_state_db_bytes_freed_total: float | None = None
    opencode_state_db_cleanup_failed_total: int | None = None
    probe_failure_reason_counts: str | None = None
    # 进程 orphan 巡检最近一轮计数。None=本次心跳没上报，不覆盖旧值
    # （同 /：最小在线态心跳不带指标，默认 0 会把巡检计数刷成 0）。
    proc_orphan_removed_total: int | None = None
    proc_orphan_kept_total: int | None = None
    proc_orphan_escalated_total: int | None = None
    proc_orphan_failed_total: int | None = None
    # R5：legacy_env 通道累计 401/403。None=本次心跳没上报，不覆盖旧值
    # （同 /：最小心跳不带指标，默认 0 会把累计量刷成 0）。
    vcs_legacy_auth_failures_401: int | None = None
    vcs_legacy_auth_failures_403: int | None = None
    log_lines: list[LogLineBody] = []
    probe_results: dict = {}
    # 续租活跃 Worker 实例（缺省=旧 worker，不续租）。
    instance_id: str = ""
    device_name: str = ""
    host_name: str = ""
    workdir: str = ""
    pid: int = 0
    # 能力声明（可缺省=旧 worker 不上报；上报即落 provider_workers 三列，best-effort）。
    capabilities: dict | list | None = None
    worker_version: str = ""


# Prompt policy gate cumulative counts are derived from the single canonical key
# list in kernel.policy_metrics. Stored in grape_t_node_metrics (migration
# 202612210001), not on runtime_credentials. None = not carried by this
# heartbeat => keep the previous value.
HeartbeatBody = create_model(
    "HeartbeatBody",
    __base__=_HeartbeatBodyBase,
    __doc__=_HeartbeatBodyBase.__doc__,
    **{metric_key: (int | None, None) for metric_key in POLICY_METRIC_KEYS},
)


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

def _log_line_rid_fallback(runtime_ids: list[int]) -> int:
    """Issue #6492：log_lines 行内未携带 runtime_id 时的回退归属。

    心跳 runtime_ids 恰为单值 → 该值即行级归属（凭据下唯一在线 runtime，
    无歧义）；多值凭据没有行级归属线索，不猜——落 0，新 worker 行内打标
    上线后自愈。
    """
    return runtime_ids[0] if len(runtime_ids) == 1 else 0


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
    # 引擎 turn/stream 级 error 帧（一手失败证据），服务端据此写
    # failure_info.message 并标记 error_source；旧 worker 不传则空列表，行为不变。
    # 帧可为文本，或带 error_kind/retriable 的 dict（结构化分类码
    # 随帧送达 failure_info，终态推导不依赖文案指纹）。
    task_errors: list[Union[str, dict]] = []
    # worker 侧已核实「输出含拒绝写证据 ∧ 工作区无 git 改动/commit」。
    # 服务端据此按 fail-closed 改记 codearts_write_denied（旧 worker 不传 = False，行为不变）。
    write_denied: bool = False


class FailBody(BaseModel):
    error: str = ""
    failure_reason: str = ""
    exit_code: int = -1
    # 服务端据此回填 agent_tasks.errors 与 events.failure_info.error_code。
    run_token: str = ""
    error_code: str = ""
    # 无 assistant 文本的失败（no content 形态）只在文字里带引擎指纹，
    # 服务端文本判据要求「provider 错误标记 + 空内容指纹」同在场，快照错误文本
    # 不含标记 → 空响应判据失效。帧随 fail 上报送达结构化 error_kind 后，恢复决策
    # 不再依赖文案。旧 worker 不传则空列表，行为不变。
    task_errors: list[Union[str, dict]] = []


class RequeueBody(BaseModel):
    """Issue #4449：容量预检排队回队。`force=True` 跳过 #1071 活跃度守卫。

    `run_token`（= 认领时刻 `started_at`，与 FailBody 同语义）：代次乐观条件，
    防止 requeue 的客户端重试（retries=4）在任务被重新 claim 后再次回队。
    """
    force: bool = False
    run_token: str = ""
    #：容量预检排队原因码（``sandbox_capacity_queue``）。非空 → 服务端按
    #「排队回池」处理：保留 created_at（FIFO/唤醒序）、不写 RECENT_FORCE_REQUEUE、
    #记连续 throttle 并在 ≥3 次后停放退避。
    queue_wait: str = ""
    session_conflict: bool = False



def _require_credential(request: Request) -> int:
    return _auth_credential(request)


def _credential_max_concurrent(cursor, credential_id) -> int:
    """凭据的 worker 总并发上限用于回显（0/缺列=不限额，Issue #6734）。

    register/heartbeat/whoami 让 worker 端感知服务端下发的上限；未迁移老库缺列时回退
    0（不限额），不阻断主链路。
    """
    try:
        cursor.execute(
            "SELECT COALESCE(max_concurrent, 0) FROM runtime_credentials WHERE id=?",
            (int(credential_id or 0),))
        row = cursor.fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _resolve_probe_fresh_window() -> int:
    """解析 register healthy-guard 探活新鲜窗口（秒）。

    默认 2×RUNTIME_PROBE_INTERVAL（interval 缺省 1800s → 窗口 3600s，缺省值与解析
    单源在 engine/probe_defaults.py::resolve_probe_interval_seconds，与 worker 周期
    探测、insight 循环同源——Issue #6187 D 上调间隔后，窗口若仍按 600s 折算（1200s）
    就会短于探测周期，#700 的 re-register 抖动会复发）；RUNTIME_PROBE_FRESH_WINDOW
    可显式覆盖。非法值（非整数/非正数/超范围）回退默认并告警，不抛异常——否则守卫
    会静默失效（#837 Suggested-1，对齐 acp_bootstrap._resolve_acp_check_timeout 模式）。
    复审 F2：interval 的 env 解析不再在本函数内联，统一走 probe_defaults 单一函数，
    与 worker/insight 三面同源（非法值一致回退告警而非导入期崩溃）。
    """
    _interval = resolve_probe_interval_seconds()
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



def _positive_int(value) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _parse_ri_platform(ri_raw) -> str:
    """[沙箱迁移] 从 runtime_info JSON 提取 platform（委托 runtime.public 单点实现）。"""
    from src.domains.runtime.public import runtime_info_platform
    return runtime_info_platform(ri_raw)

def _sanitize_ri_provider_id(ri_val, credential_id: int):
    """P2-3：runtime_info.provider_id 必须是该凭据绑定的 Provider，否则剔除。

    注册保持兼容（不 403）：伪造/错绑的 provider_id 不落库，平台/模板等其余
    runtime_info 字段保留；查询失败按“无绑定”处理（fail-closed）。
    """
    try:
        obj = (json.loads(ri_val) if isinstance(ri_val, str) and ri_val.strip()
               else (ri_val if isinstance(ri_val, dict) else {}))
    except Exception:
        return ri_val
    if not isinstance(obj, dict):
        return ri_val
    pid = str(obj.get("provider_id") or "").strip()
    if not pid:
        return ri_val
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
        allowed = {str(x) for x in (sandbox_provider_ids_by_credential(int(credential_id)) or [])}
    except Exception as _e:  # noqa: BLE001 - 读失败 => 视为未绑定（fail-closed）
        log.warning(f"register provider binding lookup failed credential={credential_id}: {_e}")
        allowed = set()
    if pid in allowed:
        return ri_val
    log.warning(f"register rejected runtime_info.provider_id: credential={credential_id} "
                f"provider={pid} reason=provider_not_bound")
    obj.pop("provider_id", None)
    obj.pop("provider_uid", None)
    return json.dumps(obj, ensure_ascii=False)


@router.post("/register", operation_id="runtime_register", summary="Register worker engines", description="Worker credential auth + idempotent agent_runtimes upsert by instance key; returns authoritative runtime ids.")
@audited
def runtime_register(body: RuntimeRegBody, request: Request, credential_id: int = Depends(_require_credential)):
    """凭据校验 + 按实例键 upsert agent_runtimes（幂等），返回 server 权威 runtime IDs。

    多实例键（multi-runtime-instance-design §3.1）：每台 worker（凭据）对每个引擎独占一行，
    多 worker 注册同名引擎并存，互不覆盖 cli_path/version/credential_id。
    """
    registered = []
    # 本次注册若与同凭据下其它活跃实例冲突，随回包下发诊断提示
    # （worker 侧据此在自身日志打印设备名/工作目录，不再只藏在服务端日志里）。
    instance_conflicts: list[dict] = []
    client_ip = _client_ip(request)
    # Admin 全局 Worker review Provider：首次 register 绑定 device，后续不同 device 拒绝。
    # legacy Provider 不强制，避免存量 Worker 重装/改名被 409 拦截。
    _device_governance = "legacy"
    try:
        from src.domains.contracts import sandbox_control as _mg_bind
        _device_governance = _mg_bind.sandbox_provider_governance_by_credential(credential_id)
    except Exception as _bg_e:  # noqa: BLE001 - 治理查询失败不阻断旧链路
        log.debug(f"register device governance lookup skipped: {_bg_e}")
    with db_lock:
        c = db.cursor()
        # 鉴权（_auth_credential）在 db_lock 外，吊销与注册存在竞态——
        # 鉴权通过后凭据被 revoke 物理删除，此处会以失效 credential_id 重新 INSERT
        # agent_runtimes（已吊销设备被残留 worker 复活）。锁内复核凭据仍存在且 active。
        c.execute("SELECT id, device_name, name FROM runtime_credentials "
                  "WHERE id=? AND status='active'", (credential_id,))
        cred_ident = c.fetchone()
        if not cred_ident:
            raise HTTPException(status_code=401, detail={"code": 401, "message": "runtime credential revoked or not found"})
        # 登记本次注册为活跃实例并续租，识别「同一稳定身份被多实例占用」。
        from src.domains.runtime.public import ensure_credential_uid as _ensure_cred_uid
        _cred_uid = _ensure_cred_uid(credential_id, c)
        _tracked: dict = {}
        if _cred_uid:
            try:
                from src.domains.runtime.engine import worker_instances as _winst
                _tracked = _winst.record_registration(
                    c, _cred_uid, cred_ident[2] or "",
                    instance_id=body.instance_id, device_name=body.device_name,
                    host_name=body.host_name, workdir=body.workdir, pid=body.pid)
            except Exception as _wi_e:
                log.warning(f"runtime_register: worker instance tracking skipped "
                            f"credential={credential_id}: {_wi_e}")
        _conflict = (_tracked or {}).get("conflict")
        if _conflict:
            instance_conflicts.append(_conflict)
            log.warning("worker_identity_conflict: " + json.dumps(
                _conflict, ensure_ascii=False))
        _existing_dev = (cred_ident[1] or "").strip()
        _new_dev = (body.device_name or "").strip()
        # 设备治理（review）与实例台账并存：绑定设备不匹配时仍拒绝注册。
        if (_device_governance == "review" and _existing_dev and _new_dev
                and _existing_dev != _new_dev):
            raise HTTPException(status_code=409, detail={
                "code": 409, "error_code": "DEVICE_MISMATCH",
                "message": "this credential is already bound to another device",
                "bound_device": _existing_dev})
        _now_iso = datetime.now(timezone.utc).isoformat()
        if _existing_dev and _new_dev and _existing_dev != _new_dev and _conflict:
            log.warning("worker_device_name_conflict: " + json.dumps({
                "event": "worker_device_name_conflict", "credential_uid": _cred_uid,
                "credential_name": cred_ident[2] or "",
                "kept_device_name": _existing_dev, "rejected_device_name": _new_dev,
                "workdir": body.workdir,
                "active_instances": (_conflict or {}).get("active_instances", []),
            }, ensure_ascii=False))
            _dev_to_write = _existing_dev
        else:
            _dev_to_write = _new_dev or _existing_dev
        c.execute("UPDATE runtime_credentials SET device_name=?, last_seen_at=?, last_ip=? WHERE id=?",
                  (_dev_to_write, _now_iso, client_ip, credential_id))
        c.execute("UPDATE runtime_credentials SET device_state='active', device_state_at=?"
                  " WHERE id=? AND device_state!='active'", (_now_iso, credential_id))
        # 凭据作用域决定 runtime 归属：user scope 的个人 worker 注册为 user scope + owner_id；
        # repo scope 用凭据行 owner_id（仓库全名），否则 set_chat_config / Engines 视图的
        # scope 判定失效（个人/仓库级引擎永远选不中，见 engine-selection §7.1）
        c.execute("SELECT scope, owner_name, owner_id, repo_key, org_id FROM runtime_credentials WHERE id=?", (credential_id,))
        cred_row = c.fetchone()
        cred_scope = (cred_row[0] if cred_row and cred_row[0] else "global").strip().lower()
        owner_id = (cred_row[2] or "") if cred_row else ""
        cred_repo_key = (cred_row[3] or "") if cred_row else ""
        # org_id 在 agent_runtimes / runtime_credentials 里均已 D105 TEXT 化
        # （varchar(36)：未归属哨兵 ''，非个人组织存组织 uuid 字符串）。旧 int()
        # 口径对 uuid7 组织恒 ValueError→0，会把非个人组织引擎误落未归属 '0'，
        # 与可见性判定的 _org_key 口径分叉。这里复用 settings._org_key 统一归一为
        # 可比较字符串（哨兵族 ''/'0'/'None'/0/None 折叠 ''，其余去空白原样保留）。
        from src.kernel.org_scope import normalize_org_id as _org_key  # kernel 叶子单源（替代 mgmt 路由层薄包装，QA A8）
        _raw_org = cred_row[4] if cred_row else None
        cred_org_id = _org_key(_raw_org)
        if cred_scope == "user" and cred_row and cred_row[1]:
            # D32-补丁：owner_id 与 grape_accounts.id 对齐（按用户名）
            # 账号表归 mgmt：走 owner 域薄原语（任意拓扑同一份语句）。原实现是
            # 「mgmt lib → foreign-only lib → 本进程库直发」三段兜底，后两段的 SQL
            # 正是跨域引用来源，且三库拓扑下必 1146（被下面的 except 吞成「owner_id
            # 保持凭据行原值」）。游标见 `account_id_by_username_first_any` 的 `cursor`
            # 语义：单库/测试拓扑复用这里的 `c`，自有 DSN 忽略它走 mgmt 连接。
            try:
                from src.domains.mgmt import public as _mgmt_public_acc
                _aid = _mgmt_public_acc.account_id_by_username_first_any(cred_row[1], cursor=c)
                if _aid:
                    owner_id = _aid
            except Exception as _acc_e:
                # 账号域不可用不阻断注册主链路（owner_id 保持凭据行原值），但要留痕
                log.debug(f"register owner_id align by username skipped ({cred_row[1]}): {_acc_e}")
        # 注册前确保凭据有 credential_uid（UUIDv4，一次性终身不变）；
        # engine_uid 由服务端按自然键（credential_uid|name|scope|owner_id|host_name）
        # 确定性派生（UUIDv5）——本机 worker 零配置，重复注册/表重建 uid 不漂移。
        # 这两条链路碰的表全归 runtime 域（configs/table_ownership.json），原语在
        # 本域 public 一份；此前绕 mgmt.user.db 属跨域 import 别域内部模块。
        from src.domains.runtime.public import ensure_credential_uid, rebase_engine_uid_references
        from src.kernel.engine_uid import derive_engine_uid, cloud_anchor_from_runtime_info
        if not _cred_uid:
            _cred_uid = ensure_credential_uid(credential_id, c)
        skills_by_name = {}
        for ls in body.local_skills or []:
            eng = (ls.get("engine") or "").strip().lower()
            if eng:
                skills_by_name[eng] = json.dumps(ls.get("skills") or [], ensure_ascii=False)
        from src.domains.runtime.engine.engine_select import merge_duplicate_engine_rows
        _rid_map = merge_duplicate_engine_rows(credential_id, c)
        for rt in body.runtimes or []:
            # 写侧归一——name 的引擎段取 engines meta 的 canonical/alias
            # （AISHELL→hwcloud），display/uid 身份只落 display_name/engine_uid/
            # instance_name。未命中 canonical/alias 时保留原值（fail-closed，不猜前缀）。
            # _raw_name 保留原值：display_name 兜底与 upsert 的别名行匹配沿用旧键。
            _raw_name = (rt.get("name") or "").strip().lower()
            if not _raw_name:
                continue
            from src.domains.runtime.engine.instances import normalize_engine_name, engine_display_name
            name = normalize_engine_name(_raw_name)
            # 未上报 display_name 时不能把 canonical 名当展示名落库：旧 hwcloud
            # 实例的展示名是 aishell（D1 旧名），直接落 name 会让它变成 hwcloud。
            _display_fallback = engine_display_name(_raw_name)
            # CLI 同名防误识别（2026-11-10， I3 整改）：显式 installed 为假值
            # 的引擎（如经能力判别排除的非 dsh 版同名 aishell 工具）不建行、不点亮——
            # 旧循环会把它 UPDATE installed=1 status=online，假行成为派单黑洞（DevSpace
            # 假 aishell-dsh 实证）。字面 False/0/"false" 三形态都命中；已有同名行顺手
            # 置 installed=0 收敛（假行点亮的存量状态在下次注册时被压回，无需等
            # reap_stale_runtimes 的 ~160s 窗口）。缺 installed 字段的旧 worker 上报
            # 不在此列（向后兼容——旧包误报 True 需 worker 升级后才被此层拦截）。
            _inst_raw = rt.get("installed")
            if _inst_raw is not None and str(_inst_raw).strip().lower() in ("false", "0"):
                # 根因修复：旧实现只写 installed=0 就 continue，既不改
                # healthy 也不记录后端能力，CLI 被移除后的存量行一直 healthy=1 继续认领
                #（17641 codearts-cred0 缺 CLI 的注册侧成因）。现在同步标记不可用并熔断。
                _cap0 = rt.get("backend_capability") if isinstance(rt.get("backend_capability"), dict) else {}
                _cap0_status = str(_cap0.get("status") or "unavailable").strip().lower()
                _cap0_reason = str(_cap0.get("reason") or "backend CLI not found / engine not installed")
                _cap0_checked = str(_cap0.get("checked_at") or datetime.now(timezone.utc).isoformat())
                _row0 = c.execute(
                    "SELECT id, last_seen_at FROM agent_runtimes "
                    "WHERE credential_id=? AND lower(name) IN (?,?) "
                    "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                    (credential_id, name, _raw_name, name)).fetchone()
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
                    from src.domains.runtime.engine.health import apply_runtime_state as _ars_reg
                    _ars_reg(c, _rid0, "offline", _row0[1] or "")
                else:
                    # 无存量行 = 从未成功注册过，不可能被认领；不告警避免每轮注册刷屏。
                    log.debug(
                        f"register: engine {name} not installed/unavailable "
                        f"(credential={credential_id}); no runtime row to mark")
                continue
            _ls_json = skills_by_name.get(name, "[]")
            # engine_uid 优先查找（UUIDv5 稳定键，表重建 uid 不漂移）；
            # 未迁移旧库（缺 engine_uid 列）回退 legacy 匹配。
            # 交叉预警修正：云引擎（i5 四段名，engine_type/provider_id/
            # template_id 不可变锚透传）派生时 name 不参与——模板/Provider 改名
            # （name 随 refresh 刷新）uid 不漂移；普通引擎无锚走 legacy 公式零回归。
            # 种子分量 id→uid 升格：i5 透传 provider_uid/template_uid
            # （UUIDv4 终身不变）时种子切 uid 公式（id/name 均不参与，表重建/
            # 库恢复零漂移）；仅 id 锚（老 worker）沿用 id 公式（过渡）。

            # P1-4：先按凭据绑定列表净化 runtime_info.provider_id/provider_uid，
            # 再计算 cloud anchor，避免伪造 anchor 被写进 engine_uid/agent_runtimes。
            _ri_sanitized = _sanitize_ri_provider_id(
                rt.get("runtime_info") or "{}", credential_id)
            _anchor = cloud_anchor_from_runtime_info(
                {**rt, "runtime_info": _ri_sanitized})
            # uid 种子取归一后的 name（= 落库值），与 db_setup 的
            # 646/1011 重派生（按库中 name 派生）同一输入。用归一前的 _raw_name
            # 播种会让同一行在注册与重派生两路得到两个 uid，重派生期整轨 rebase。
            _engine_uid = derive_engine_uid(_cred_uid, name, cred_scope, owner_id, "",
                                             engine_type=_anchor[0],
                                             provider_id=_anchor[1],
                                             template_id=_anchor[2],
                                             provider_uid=_anchor[3],
                                             template_uid=_anchor[4])
            # 注册的命中行始终由下方 (credential_id, lower(name)) 查询决定——按
            # engine_uid 预查一次的行为已移除（其结果从未被消费，只是每注册多付一次
            # 查询）；存量行 engine_uid 的比对走下方 _row_uid 单列读通道。
            # upsert 查找键收敛为 (credential_id, lower(name))——
            # scope/owner_id/org_id/repo_key 是凭据派生属性，命中既有行后原地同步，
            # 引擎 id 天然稳定（scope 往返切换不再 INSERT 新行 + id 全量变更）。
            # 多行历史脏数据时取 MAX(id)（与 scope 切换去重「保留最新行」口径一致，
            # 重复行已由上方 merge_duplicate_engine_rows 合并）。

            # 归一后新旧名都可能命中同一逻辑引擎（存量 AISHELL 行 vs
            # 本次 hwcloud）；先认 canonical 行，再回退原值行，避免归一改名后另插重复行。
            c.execute("SELECT id, scope, owner_id, repo_key, org_id, desired_plugins FROM agent_runtimes "
                      "WHERE credential_id=? AND lower(name) IN (?,?) "
                      "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                      (credential_id, name, _raw_name, name))
            row = c.fetchone()
            # / ：命中行的存量 engine_uid——与本次派生值不同说明
            # 身份过了变换（锚定过渡，或归一改名让无锚引擎的种子变了），UPDATE 前
            # 必须先按映射改绑引用轨道，否则池/能力/任务/消息引用落空成孤儿。
            # 未迁移旧库（缺 engine_uid 列）读失败 → 无从比对，按空处理。
            _row_uid = ""
            if row:
                try:
                    _ou = c.execute("SELECT engine_uid FROM agent_runtimes WHERE id=?",
                                    (row[0],)).fetchone()
                    _row_uid = (_ou[0] or "") if _ou else ""
                except Exception:
                    _row_uid = ""

            # role_tags 显式声明（JSON 数组）；空列表不覆盖已有手工配置
            _role_tags_json = ""
            try:
                _rt = rt.get("role_tags") or []
                if isinstance(_rt, list) and _rt:
                    _role_tags_json = json.dumps([str(t).strip().lower() for t in _rt if str(t).strip()], ensure_ascii=False)
            except Exception:
                _role_tags_json = ""
            # 配置模型（worker 上报本机配置解析结果；空=未上报，
            # 不覆盖既有值——未升级 worker 重注册不会抹掉历史/兜底值，同 模式）
            # 注意：UPDATE/INSERT 两个分支都要用，定义必须提到分支外
            _model_name = str(rt.get("model") or "").strip()[:120]
            _ri_val = _ri_sanitized
            _ri_platform = (rt.get("provider") or "").strip() or _parse_ri_platform(_ri_val)
            _ri_type = (rt.get("runtime_type") or "").strip() or ("cloud" if _ri_platform else "local")
            # 存量行是否已由 provider 托管；UPDATE 分支在回写前读取，INSERT 分支即 False。
            _prior_cloud = False
            if row:
                rid = row[0]
                _row_desired_json = row[5] or "[]"

                # 降级守卫——已 healthy 且探活新鲜的行不被 worker
                # 瞬时 ACP 握手超时打回 0（UPDATE 的 1→0 方向过守卫）
                # （健康值经 _register_healthy_guard，其余字段保留 //凭据同步）；
                # 注册回写 engine_uid/credential_uid 稳定键。
                # [2026-11-15 空壳修复] 云元数据三值定义已提升至 if row 分支外（本函数
                # 上方），INSERT 分支同用——原只在 UPDATE try 内定义，新引擎行首插
                # 落列默认 local/'{}'/''，M1 E2E 引擎 30 空壳根因。
                # Issue #4515：下方会按本次奏报回写 provider/runtime_type，先把存量语义
                # 读出来——已落 provider 或 runtime_type=cloud 的行由 provider 容量托管，
                # 本机推导值不得改写。读失败按「可能是云引擎」处理：宁可本轮不写，
                # 也不把云容量压成本机上限。
                _prior_cloud = True
                try:
                    _pr = c.execute(
                        "SELECT COALESCE(provider,''), COALESCE(runtime_type,'') "
                        "FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
                    _prior_cloud = bool((_pr[0] or "").strip()) or \
                        str((_pr[1] or "")).strip().lower() == "cloud"
                except Exception as _pre:
                    log.warning(f"register: read stored runtime type failed for {name}: {_pre}")
                try:
                    # [沙箱迁移 e1ab9a6bc] 注册回写 runtime_type/runtime_info/provider——
                    # 云引擎（cloud_worker）的平台/模板元数据；本地引擎保持 local/{} 零变化
                    # status+last_seen_at 改走统一写入口 apply_runtime_state
                    # （同事务写，含遗留 health 列派生同步），消除在线态二次写窗口。
                    apply_runtime_state(c, rid, "online", datetime.now(timezone.utc).isoformat())
                    # 配置模型（worker 上报本机配置解析结果；空=未上报，
                    # 不覆盖既有值——同 模式）。参数顺序：rid 必须最后（基线
                    # 缺陷修复——占位符与参数错位会让整个 UPDATE 失败）。
                    _model_name = str(rt.get("model") or "").strip()[:120]
                    c.execute("UPDATE agent_runtimes SET name=?, version=?, healthy=?, installed=1, cli_path=?, local_skills=?, worker_version=?, engine_uid=?, credential_uid=?, runtime_info=?, provider=?, runtime_type=?"
                              + (", role_tags=?" if _role_tags_json else "")
                              + (", model_name=?, model_source='worker_report', model_reported_at=?" if _model_name else "")
                              + " WHERE id=?",
                              (name, rt.get("version", ""), _register_healthy_guard(c, rid, bool(rt.get("healthy", True))),
                               rt.get("cli_path", ""), _ls_json, body.cli_version,
                               _engine_uid, _cred_uid,
                               _ri_val if isinstance(_ri_val, str) and _ri_val.strip() else "{}",
                               _ri_platform, _ri_type)
                              + ((_role_tags_json,) if _role_tags_json else ())
                              + (( _model_name, datetime.now(timezone.utc).isoformat()) if _model_name else ())
                              + (rid,))
                except Exception:
                    # 未迁移旧库（缺 uid 列）降级 legacy 更新（保留 // 语义）
                    apply_runtime_state(c, rid, "online", datetime.now(timezone.utc).isoformat())
                    _model_name = str(rt.get("model") or "").strip()[:120]
                    c.execute("UPDATE agent_runtimes SET name=?, version=?, healthy=?, installed=1, cli_path=?, local_skills=?, worker_version=?"
                              + (", role_tags=?" if _role_tags_json else "")
                              + (", model_name=?, model_source='worker_report', model_reported_at=?" if _model_name else "")
                              + " WHERE id=?",
                              (name, rt.get("version", ""), _register_healthy_guard(c, rid, bool(rt.get("healthy", True))),
                               rt.get("cli_path", ""), _ls_json, body.cli_version)
                              + ((_role_tags_json,) if _role_tags_json else ())
                              + (( _model_name, datetime.now(timezone.utc).isoformat()) if _model_name else ())
                              + (rid,))
                else:
                    # 锚定过渡 / 归一改名：命中行存量 uid 与
                    # 本次派生值不一致 → 注册即按映射改绑（引擎行 uid + 池/能力/
                    # 任务/会话引用轨道整体 rebase，不留孤儿，改名/合流零漂移）
                    if _row_uid and _row_uid != _engine_uid:
                        _rb = rebase_engine_uid_references(c, _row_uid, _engine_uid)
                        log.info("engine_change_event: " + json.dumps(
                            {"event": "engine_uid_anchor_rebased", "runtime_id": rid,
                             "engine": name, "old_engine_uid": _row_uid,
                             "new_engine_uid": _engine_uid, "report": _rb},
                            ensure_ascii=False))

                # 凭据派生属性原地同步（纵深防御：即使 scope 切换路径
                # 漏改，注册也会把引擎行拉回与凭据一致），变化时输出结构化事件。
                if ((row[1] or "") != cred_scope or (row[2] or "") != owner_id
                        or (row[3] or "") != (cred_repo_key or "")
                        or _org_key(row[4]) != _org_key(cred_org_id)):
                    c.execute("UPDATE agent_runtimes SET scope=?, owner_id=?, repo_key=?, org_id=? WHERE id=?",
                              (cred_scope, owner_id, cred_repo_key, str(cred_org_id), rid))
                    _ev = {"event": "engine_scope_synced", "credential_id": credential_id,
                           "runtime_id": rid, "engine": name,
                           "old": {"scope": row[1] or "", "owner_id": row[2] or "",
                                   "repo_key": row[3] or "", "org_id": _org_key(row[4])},
                           "new": {"scope": cred_scope, "owner_id": owner_id,
                                   "repo_key": cred_repo_key, "org_id": cred_org_id}}
                    log.info("engine_change_event: " + json.dumps(_ev, ensure_ascii=False))

            else:
                try:
                    c.execute(
                        # 合并: HEAD 模型三字段 + uid 稳定键 + role_tags
                        # [2026-11-15 空壳修复] 首次 INSERT 补 runtime_info/provider/
                        # runtime_type 三列——与 UPDATE 分支（:441-470 云元数据回写）同源
                        # 同值。原 INSERT 不含这三列 → 新引擎行落列默认 local/'{}'/''；
                        # 若 worker 的 hash-diff 下一轮判定「未变化」跳过注册（
                        # _refresh_templates 的 _changed 按 runtime_info 对比，但
                        # hash 含本地列表全量），空壳永不回填 → 认领时 build_context
                        # 读到 provider='' 误判本地引擎 → dispatch_execution only for
                        # cloud sandbox, got BwrapSandbox（M1 E2E 引擎 30 实证：

                        # INSERT 空壳，靠第二轮 UPDATE 或手工修才转 cloud）。
                        "INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`, version, healthy, installed, status, last_seen_at, cli_path, scope, owner_id, local_skills, repo_key, worker_version, org_id, role_tags, engine_uid, credential_uid, runtime_info, provider, runtime_type, model_name, model_source, model_reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (credential_id, name, rt.get("display_name") or _display_fallback, name, rt.get("version", ""),
                         1 if rt.get("healthy", True) else 0, 1, "online",
                         datetime.now(timezone.utc).isoformat(), rt.get("cli_path", ""), cred_scope, owner_id, _ls_json, cred_repo_key, body.cli_version, cred_org_id, _role_tags_json, _engine_uid, _cred_uid,
                         _ri_val if isinstance(_ri_val, str) and _ri_val.strip() else "{}",
                         _ri_platform, _ri_type,
                         _model_name, "worker_report" if _model_name else "",
                         datetime.now(timezone.utc).isoformat() if _model_name else ""))
                except Exception:
                    # 未迁移旧库（缺 uid 列）降级 legacy 插入（保留 // 语义）
                    c.execute(
                        "INSERT INTO agent_runtimes (credential_id, name, display_name, `binary`, version, healthy, installed, status, last_seen_at, cli_path, scope, owner_id, local_skills, repo_key, worker_version, org_id, role_tags, model_name, model_source, model_reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (credential_id, name, rt.get("display_name") or _display_fallback, name, rt.get("version", ""),
                         1 if rt.get("healthy", True) else 0, 1, "online",
                         datetime.now(timezone.utc).isoformat(), rt.get("cli_path", ""), cred_scope, owner_id, _ls_json, cred_repo_key, body.cli_version, cred_org_id, _role_tags_json,
                         _model_name, "worker_report" if _model_name else "",
                         datetime.now(timezone.utc).isoformat() if _model_name else ""))
                rid = c.lastrowid
                _row_desired_json = "[]"
            # 未上报展示名时修复被 canonical 名污染的存量展示名（旧 hwcloud 行
            # display_name 落成 hwcloud → 纠正回 aishell）；用户自定义展示名不动。
            if not rt.get("display_name"):
                try:
                    c.execute(
                        "UPDATE agent_runtimes SET display_name=? WHERE id=? "
                        "AND (display_name IS NULL OR display_name='' "
                        "OR lower(display_name)=?)",
                        (_display_fallback, rid, name))
                except Exception as _dn_e:  # noqa: BLE001 - 展示名修复失败不阻断注册
                    log.debug(f"register: display_name repair failed for {name}: {_dn_e}")
            # B：云引擎 max_concurrent 由 provider max_sandboxes 派生
            # （min(现值, max_sandboxes)，只向下收敛）——认领准入的容量闸按 provider
            # 容量判定，引擎并发上限与之对齐才不会有「准入 20 / provider 1」的空转。
            # 未上报 provider 锚 / provider 配置缺行 / 读失败 → 不改动（fail-open）。
            try:
                from src.domains.runtime.engine.sandbox_capacity import (
                    apply_cloud_max_concurrent as _apply_mc)
                _apply_mc(c, rid, _ri_type, _ri_val)
            except Exception as _mc_e:
                log.warning(f"register: derive max_concurrent failed for {name}: {_mc_e}")
            # Issue #4515：worker 上报的并发上限落库。云引擎并发由 provider 容量派生
            # （apply_cloud_max_concurrent），本机内存推导不得覆盖；人工设置
            # （source=manual）同样不被后续注册覆盖。
            _reported_mc = _positive_int(rt.get("max_concurrent"))
            if _reported_mc:
                if _ri_type != "cloud" and not _prior_cloud:
                    try:
                        _src_row = c.execute(
                            "SELECT COALESCE(max_concurrent_source,'') FROM agent_runtimes WHERE id=?",
                            (rid,)).fetchone()
                        _src = str((_src_row or [""])[0] or "").strip().lower()
                    except Exception as _srce:
                        # 读不出来不猜「非 manual」：宁可本轮不写，也不覆盖人工设置。
                        log.warning(f"register: read max_concurrent_source failed for {name}: {_srce}")
                        _src = None
                    if _src is not None and _src != "manual":
                        try:
                            c.execute("UPDATE agent_runtimes SET max_concurrent=? WHERE id=?",
                                      (_reported_mc, rid))
                        except Exception as _mcw:
                            log.warning(f"register: persist reported max_concurrent failed for {name}: {_mcw}")
            # Issue #3928：注册上报的后端能力落库（available 清熔断；unavailable
            # 立即 healthy=0 + 熔断；degraded 仅挡认领，保留 healthy 语义）。
            try:
                _cap = rt.get("backend_capability")
                if isinstance(_cap, dict) and _cap.get("status"):
                    from src.domains.runtime.engine import backend_health as _bh_reg2
                    _bh_reg2.observe_capability(
                        c, rid, str(_cap.get("status")), str(_cap.get("reason") or ""),
                        str(_cap.get("checked_at") or ""))
            except Exception as _cap_e:
                log.warning(f"register: backend capability apply failed for {name}: {_cap_e}")
            # LLM provider 注册/启用期校验——worker 上报的 provider 状态
            # 落库；明确缺失 → llm_provider_ok=0 + healthy=0（存量行不进调度池，
            # 派发链路不再产生 `No LLM provider configured` 500）。
            try:
                from src.domains.runtime.engine import provider_check as _pc_reg
                _pc_reg.apply_registration_state(
                    c, rid, name, rt.get("llm_provider") if isinstance(rt.get("llm_provider"), dict) else None)
            except Exception as _pc_e:
                log.warning(f"register: llm provider check failed for {name}: {_pc_e}")
            # （B 档）：模型对齐结论落库——worker 对 hermes/opencode 上报
            # model_alignment{status,reason,checked_at,consecutive_failures}；misaligned
            # 只把该引擎 healthy=0（服务端不派单），同机其它引擎与代码升级不受影响。
            try:
                from src.domains.runtime.engine import model_alignment as _ma_reg
                _ma_reg.apply_registration_state(
                    c, rid, name,
                    rt.get("model_alignment") if isinstance(rt.get("model_alignment"), dict) else None)
            except Exception as _ma_e:
                log.warning(f"register: model alignment apply failed for {name}: {_ma_e}")
            # 锚快照持久化（engine_type/provider_id/template_id/
            # provider_uid/template_uid 五列，001 迁移加列）——派生源修正后
            # 存量行可离线重算（002 重派派生迁移消费）；未迁移旧库缺列时降级跳过。
            try:
                c.execute(
                    "UPDATE agent_runtimes SET engine_type=?, provider_id=?, template_id=?, "
                    "provider_uid=?, template_uid=? WHERE id=?",
                    (_anchor[0] or "", _anchor[1] or "", _anchor[2] or "",
                     _anchor[3] or "", _anchor[4] or "", rid))
            except Exception:
                pass
            # 执行侧 env 可见性上报（可选字段 env_visibility，见 worker 探针）。
            # 只存键清单与判定，不落任何令牌值；verdict 仅 ok/fail，其它归一 unknown。
            _ev = rt.get("env_visibility") if isinstance(rt, dict) else None
            if isinstance(_ev, dict):
                try:
                    _ev_json = json.dumps(_shrink_env_visibility(_ev), ensure_ascii=False)
                    _ev_verdict = str(_ev.get("verdict") or "").strip().lower()
                    if _ev_verdict not in ("ok", "fail"):
                        _ev_verdict = "unknown"
                    # 探测时间取**探针自己的时间戳**，不是本次注册时间：否则每轮注册都把
                    # 「结论新鲜度」刷新，被隔离的 worker 永远等不到 TTL 过期（领不到任务→
                    # 无法产生新结论→心跳续期→永久隔离）。探针没带时间才退回当前时间。
                    _ev_at = ""
                    try:
                        _at_raw = _ev.get("at")
                        _at_num = float(_at_raw)
                        _ev_at = datetime.fromtimestamp(_at_num, timezone.utc).isoformat()
                    except (TypeError, ValueError, OSError, OverflowError):
                        _ev_at = datetime.now(timezone.utc).isoformat()
                    c.execute(
                        "UPDATE agent_runtimes SET env_visibility=?, env_probe_verdict=?, "
                        "env_probed_at=? WHERE id=?",
                        (_ev_json, _ev_verdict, _ev_at, rid))
                except Exception as _ev_e:
                    log.warning(f"runtime_register: env_visibility store failed rid={rid}: {_ev_e}")
            # A8b：声明即收窄——worker 上报的 role_tags 播种为角色能力行，
            # 特殊场景机器（如 only-sre）升级后仍只认领声明角色；
            # 未声明维持存量口径：自动补 'all'（任意角色可认领）；
            # tags_user_set=1 或已有非 all 角色行 → 不覆盖。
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
            # 后续：补齐判定只看角色行（旧口径用「任意一行」→ 派生行会
            # 永久挡住补 all）。声明非法/为空 → 补 all；UI 手工清空（user_set）→ 不动。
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
            # capabilities 写入后同步 agent_tags 派生缓存（注册路径原先漏了这一步，
            # 导致新机器 agent_tags 为空、前端按 tags 过滤时被漏掉——sre-personal-machine 修复）
            from src.domains.mgmt.routes.settings import _sync_agent_tags
            _sync_agent_tags(rid, c)
            # 三维度派生标签（engine:/scope:/scene:）落 capabilities 冒号行
            # + JSON 快照刷新（selector 圈池数据底座；注册链先写，心跳链幂等收敛）
            try:
                from src.domains.runtime.engine.agent_tags import sync_derived_agent_tags as _sdat
                _st_row = c.execute("SELECT scene_tags FROM agent_runtimes WHERE id=?", (rid,)).fetchone()
                # [云引擎标签修复] engine: 维度按 engine_type 派生（云四段名不入标签）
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
        _cred_max = _credential_max_concurrent(c, credential_id)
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
    _resp = {"runtimes": registered, "server_url": _server_url(), "probe_url": probe_url,
             "max_concurrent": _cred_max}
    if instance_conflicts:
        _resp["instance_conflicts"] = instance_conflicts
    return _resp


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
        # 只更新本次真的上报了的指标列：worker 的「最小在线态心跳」只保 last_seen，
        # 不带 metrics；旧实现无条件写 0.0，会把它之前完整心跳采到的真实值抹成 0
        # （看板几秒内「有数据 → 全 0 → 有数据」来回跳的根因）。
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
        # spec 为空时不覆盖（兼容旧版 worker 不上报 spec）
        if body.spec:
            _set.append("spec=?")
            _vals.append(body.spec)
        # ACP 状态库指标（本分支特性，迁移见 runtime/migrations/acp_state_db_metrics_columns.py）：
        # 模型字段恒有默认值，随心跳一并写回；基线侧的动态 SET 构造未覆盖这四列。
        for _acp_col, _acp_val in (("acp_state_db_bytes", body.acp_state_db_bytes),
                                   ("acp_state_db_cleanup_counts", body.acp_state_db_cleanup_counts),
                                   ("acp_state_db_bytes_freed_total", body.acp_state_db_bytes_freed_total),
                                   ("acp_resume_skipped_total", body.acp_resume_skipped_total)):
            _set.append(f"{_acp_col}=?")
            _vals.append(_acp_val)
        # janitor 累计量只在本次心跳真的携带时写，避免最小在线态心跳清零。
        for _jan_col, _jan_val in (("tmp_janitor_removed_items_total",
                                    body.tmp_janitor_removed_items_total),
                                   ("tmp_janitor_removed_bytes_total",
                                    body.tmp_janitor_removed_bytes_total),
                                   ("session_tmpdir_space_fallback_total",
                                    body.session_tmpdir_space_fallback_total),
                                   ("session_tmpdir_high_usage_total",
                                    body.session_tmpdir_high_usage_total),
                                   ("session_tmpdir_unavailable_total",
                                    body.session_tmpdir_unavailable_total)):
            if _jan_val is not None:
                _set.append(f"{_jan_col}=?")
                _vals.append(_jan_val)
        # （第 4 轮复审 F1）：codearts 残留快照同口径——只在携带时写，
        # 避免最小在线态心跳把 sweeper 的最近扫描值清零（列由迁移 202612030001 补）。
        for _ca_col, _ca_val in (("codearts_tasks_residual_dirs",
                                  body.codearts_tasks_residual_dirs),
                                 ("codearts_tasks_residual_bytes",
                                  body.codearts_tasks_residual_bytes)):
            if _ca_val is not None:
                _set.append(f"{_ca_col}=?")
                _vals.append(_ca_val)
        # Issue #6708：opencode 状态库 + 探活失败归因指标（口径同 acp：模型字段恒有
        # 默认值，随心跳一并写回；列由注册式迁移 202612240002 补齐）。
        for _oc_col, _oc_val in (("opencode_state_db_bytes", body.opencode_state_db_bytes),
                                 ("opencode_state_db_wal_bytes", body.opencode_state_db_wal_bytes),
                                 ("opencode_state_db_total_bytes", body.opencode_state_db_total_bytes),
                                 ("opencode_state_db_growth_bytes", body.opencode_state_db_growth_bytes),
                                 ("opencode_state_db_cleanup_counts", body.opencode_state_db_cleanup_counts),
                                 ("opencode_state_db_bytes_freed_total", body.opencode_state_db_bytes_freed_total),
                                 ("opencode_state_db_cleanup_failed_total", body.opencode_state_db_cleanup_failed_total),
                                 ("probe_failure_reason_counts", body.probe_failure_reason_counts)):
            if _oc_val is not None:
                _set.append(f"{_oc_col}=?")
                _vals.append(_oc_val)
        # 进程 orphan 巡检计数同口径——只在携带时写（列由迁移 202612160006 补）。
        for _po_col, _po_val in (("proc_orphan_removed_total",
                                  body.proc_orphan_removed_total),
                                 ("proc_orphan_kept_total",
                                  body.proc_orphan_kept_total),
                                 ("proc_orphan_escalated_total",
                                  body.proc_orphan_escalated_total),
                                 ("proc_orphan_failed_total",
                                  body.proc_orphan_failed_total)):
            if _po_val is not None:
                _set.append(f"{_po_col}=?")
                _vals.append(_po_val)
        # R5：legacy_env 通道累计量同口径——只在携带时写
        # （列由迁移 202612180001 补，供 insight 转节点序列）。
        for _vc_col, _vc_val in (("vcs_legacy_auth_failures_401",
                                  body.vcs_legacy_auth_failures_401),
                                 ("vcs_legacy_auth_failures_403",
                                  body.vcs_legacy_auth_failures_403)):
            if _vc_val is not None:
                _set.append(f"{_vc_col}=?")
                _vals.append(_vc_val)
        _set.append("device_state_at=CASE WHEN device_state='active' THEN device_state_at ELSE ? END")
        _vals.append(now)
        _set.append("device_state='active'")
        c.execute(f"UPDATE runtime_credentials SET {', '.join(_set)} WHERE id=?",
                  _vals + [credential_id])
        # Prompt policy counters live in the dedicated node metrics table (not
        # runtime_credentials): None = not carried => keep old value.
        # Observability write must be isolated from the heartbeat path: a
        # missing/broken metrics table degrades policy metrics only; it must not
        # turn every heartbeat into HTTP 500 and mark healthy workers offline.
        try:
            _pp_rows = []
            for _pp_key in POLICY_METRIC_KEYS:
                _pp_val = getattr(body, _pp_key, None)
                if _pp_val is None:
                    continue
                _pp_rows.append((credential_id, _pp_key, int(_pp_val), now))
            if _pp_rows:
                c.executemany(
                    "INSERT INTO grape_t_node_metrics"
                    " (credential_id, metric_key, metric_value, updated_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(credential_id, metric_key) DO UPDATE SET"
                    " metric_value=excluded.metric_value, updated_at=excluded.updated_at",
                    _pp_rows,
                )
        except Exception as _ppm_err:
            global _POLICY_NODE_METRICS_DEGRADED_WARNED
            if not _POLICY_NODE_METRICS_DEGRADED_WARNED:
                _POLICY_NODE_METRICS_DEGRADED_WARNED = True
                log.warning(
                    "runtime_heartbeat: policy node metrics degraded "
                    "(write skipped, heartbeat continues) credential=%s: %s",
                    credential_id, _ppm_err)
            else:
                log.debug(
                    "runtime_heartbeat: policy node metrics still degraded "
                    "credential=%s: %s", credential_id, _ppm_err)
        # 心跳续租本实例，避免仅靠（可能跳过未变化引擎的）周期注册导致
        # 活跃实例租约提前过期；实例行缺失时不由心跳重建（注册缺失不应被心跳掩盖）。
        if body.instance_id or body.workdir or body.host_name:
            try:
                from src.domains.runtime.public import ensure_credential_uid as _ensure_hb_uid
                from src.domains.runtime.engine import worker_instances as _winst_hb
                _hb_cred_uid = _ensure_hb_uid(credential_id, c)
                if _hb_cred_uid:
                    _winst_hb.renew_instance(
                        c, _hb_cred_uid, instance_id=body.instance_id,
                        device_name=body.device_name, host_name=body.host_name,
                        workdir=body.workdir, pid=body.pid)
            except Exception as _wi_hb_e:
                log.warning(f"runtime_heartbeat: worker instance lease renew skipped "
                            f"credential={credential_id}: {_wi_hb_e}")
        if body.runtime_ids:
            ph = ",".join("?" for _ in body.runtime_ids)
            c.execute(f"UPDATE agent_runtimes SET status='online', last_seen_at=? "
                      f"WHERE id IN ({ph}) AND credential_id=? AND COALESCE(installed,1)!=0",
                      [now] + body.runtime_ids + [credential_id])
            # worker 上报的引擎探测结果写入 DB（probe_* 列已由 db_setup.py 自动迁移添加）
            # 按 last_probe 幂等去重——同一观测（相同 last_probe）重放只刷新状态，
            # 不递增/重置 probe_fail_count、不动 healthy，避免心跳重放导致计数虚增与 Runtime 误摘除。
            if body.probe_results:
                for _pname, _pdata in body.probe_results.items():
                    _pstatus = (_pdata.get("status") or "pending") if isinstance(_pdata, dict) else "pending"
                    _platency = (_pdata.get("latency") or 0) if isinstance(_pdata, dict) else 0
                    _plast = (_pdata.get("last_probe") or now) if isinstance(_pdata, dict) else now
                    _perror = (_pdata.get("error") or "") if isinstance(_pdata, dict) else ""
                    # probe_deep 的失败分类（）：与 probe_error 分开落库，
                    # 运维据此区分鉴权过期/网络/模型响应慢，不必读被截断的错误串。
                    _preason = ((str(_pdata.get("reason") or "")
                                if isinstance(_pdata, dict) else ""))[:32]
                    # 启动期并发占用不是引擎失败。按唯一判据归一为
                    # concurrent_occupied 落库，使健康分级、后端能力闸与认领闸读到同一状态。
                    from src.domains.runtime.engine.health import (
                        PROBE_CONCURRENT_STATUS as _CONCURRENT_STATUS,
                        is_concurrent_occupied as _is_concurrent)
                    _concurrent = _is_concurrent(_pstatus, _preason, _perror)
                    if _concurrent:
                        _pstatus = _CONCURRENT_STATUS
                    # 注册写已把 name 收敛为 canonical，探针上报可能仍是
                    # 别名（如 AISHELL）；匹配前按同一 descriptor 归一，canonical 与原值
                    # 同时命中，避免别名上报时探活状态静默漏落库。
                    from src.domains.runtime.engine.instances import normalize_engine_name
                    _pname_raw = str(_pname or "").strip().lower()
                    _pname_norm = normalize_engine_name(_pname_raw)
                    _prid_row = c.execute(
                        "SELECT id FROM agent_runtimes WHERE lower(name) IN (?,?) AND credential_id=? "
                        "ORDER BY CASE WHEN lower(name)=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
                        (_pname_norm, _pname_raw, credential_id, _pname_norm)).fetchone()
                    _prid = _prid_row[0] if _prid_row else 0
                    # 取已存 probe_last：相同观测重放 → 幂等（仅刷新字段，不动计数/健康）
                    # 读、写都锚定已解析的 _prid，同一观测只落一行，避免双拼写行被一并刷新。
                    _existing_last = c.execute(
                        "SELECT probe_last FROM agent_runtimes WHERE id=?",
                        (_prid,)).fetchone()
                    _existing_last = (_existing_last[0] if _existing_last else "") or ""
                    if _plast and _plast == _existing_last:
                        # 相同观测重放：只刷新 probe_* 字段（值相同，幂等），不触碰 probe_fail_count / healthy
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=? "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid)
                        )
                        continue
                    # 新观测落后端能力态（缺 CLI 立即 healthy=0 + 熔断；
                    # ok 清熔断；degraded 只挡认领不碰 healthy 阈值）。
                    # 并发占用观测不驱动能力闸——它既不能摘认领资格，
                    # 也不能改写已有熔断（缺的是可用性证据，不是失败证据）。
                    if _prid and not _concurrent:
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
                    # 新观测（last_probe 不同 / 旧 Worker 无 last_probe 回退 now 每次不同）：
                    # probe_status 联动 healthy：ok→升级（纠正 --version 误判），fail→降级（实际不能干活）
                    # skip/pending/refused 不动 healthy，保留 --version 的结果
                    # 启动期并发占用（concurrent_occupied）不是引擎失败——
                    # 只刷新探活观测，不加 probe_fail_count、不改 healthy，避免开流水线瞬间清零。
                    if _concurrent:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, "
                            "probe_last=?, probe_error=?, probe_reason=? WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid))
                        log.info(f"runtime probe concurrent_occupied (not counted as failure): "
                                 f"engine={_pname} credential={credential_id}")
                        continue
                    if _pstatus == "ok":
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=?, "
                            "probe_fail_count=0, probe_spawn_fail_count=0, "
                            "healthy=CASE WHEN COALESCE(installed,1)=0 THEN healthy ELSE 1 END "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason,
                             _prid)
                        )
                        # 连续 ok 计数 + 达 M 次且此前有告警/降级/解绑事实 → 自动加回场景 + 对账
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_probe_ok(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime probe ok recovery hook failed (runtime={_prid}): {_rce}")
                    elif _pstatus in ("fail", "model_unreachable"):
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=?, "
                            "probe_fail_count=probe_fail_count+1, probe_spawn_fail_count=0, "
                            "healthy=CASE WHEN probe_fail_count+1>=2 THEN 0 ELSE healthy END "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid)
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
                        # 子进程起不来（fd 打满/资源不足）= 环境故障，
                        # 不计入「探活连续失败」（probe_fail_count），偶发资源紧张不摘除引擎。
                        # 复审：但持续资源类故障不能让引擎永远 healthy 继续接单——
                        # 独立计数 probe_spawn_fail_count，连续达到 _PROBE_SPAWN_FAIL_TRIP 次
                        # （env RUNTIME_PROBE_SPAWN_FAIL_TRIP 可调，默认 50）后降级 healthy=0，
                        # probe_error 附修复指引；下次 ok 探活清零计数并恢复 healthy=1。
                        # fail/model_unreachable 说明进程已成功 spawn，连败链断开 → 同步清零。
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=?, "
                            "probe_spawn_fail_count=probe_spawn_fail_count+1, "
                            "healthy=CASE WHEN probe_spawn_fail_count+1>=? THEN 0 ELSE healthy END "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason,
                             _PROBE_SPAWN_FAIL_TRIP, _prid)
                        )
                        _sf = c.execute(
                            "SELECT probe_spawn_fail_count FROM agent_runtimes WHERE id=?",
                            (_prid,)).fetchone()
                        _sf_count = (_sf[0] or 0) if _sf else 0
                        if _sf_count >= _PROBE_SPAWN_FAIL_TRIP:
                            _sf_hint = (
                                f" | spawn_failed x{_sf_count}: persistent resource exhaustion "
                                "(EMFILE/ENOMEM/EAGAIN); fix: raise fd limit (LimitNOFILE=524288 / ulimit -n), "
                                "free memory, restart worker; engine re-enabled automatically on next ok probe")
                            c.execute(
                                "UPDATE agent_runtimes SET probe_error=?, healthy=0 "
                                "WHERE id=?",
                                (_perror + _sf_hint, _prid)
                            )
                        log.warning(f"runtime probe spawn_failed (not counted as consecutive failure, "
                                    f"spawn_fail_count={_sf_count}/{_PROBE_SPAWN_FAIL_TRIP}): "
                                    f"engine={_pname} credential={credential_id} error={_perror[:200]}")
                        # spawn_failed 连续计数 + 持续时长 → 强告警 / degraded 标记（不摘除）
                        if _prid:
                            try:
                                from src.domains.runtime.engine import recovery as _recovery
                                _recovery.note_spawn_failed(c, _prid)
                            except Exception as _rce:
                                log.warning(f"runtime spawn_failed window hook failed (runtime={_prid}): {_rce}")
                    else:
                        c.execute(
                            "UPDATE agent_runtimes SET probe_status=?, probe_latency=?, probe_last=?, "
                            "probe_error=?, probe_reason=? "
                            "WHERE id=?",
                            (_pstatus, _platency, _plast, _perror, _preason, _prid)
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

            # busy_slots 对账（2026-08-29 修复）：
            # 原代码只在 claim 成功时对账，但 claim 不到任务时永远不对账 → 泄漏永久不修复。
            # 在心跳中定期对账：busy_slots 与实际 running/dispatched 任务数不一致时重置。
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
            # 心跳链派生标签刷新（scene_tags 维护/scope 切换随心跳幂等收敛；
            # 只动冒号派生行，用户手设能力行不触碰）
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
                        # 后续：心跳兜底改成「角色行为空就补」——
                        # 有声明按声明（A8b 声明即收窄），无声明补 all。
                        # 2026-11-24：不再用 tags_user_set 做闸门——清空已被前端+接口双层
                        # 禁止（EMPTY_ROLE_TAGS），`user_set=1 且零角色行`只剩历史遗留，
                        # 闸门会让它永久 fail-closed；是否覆盖由两步原语内部判定
                        # （seed 见 user_set 即返回空，ensure 只在 has_role_rows 为假时补）。
                        # 顺序：先补角色行，再刷新派生标签快照，否则快照不含新行，
                        # `GET /runtimes/{id}/tags` 会滞后到下一跳（QA 复审 Info）。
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
                        # [云引擎标签修复] engine: 维度按 engine_type 派生（云四段名不入标签）
                        _sdat_hb(c, _rid, _hb_row[0], _hb_row[3], _hb_row[1], engine_uid=_hb_row[2] or "",
                                 engine_type=_et_hb)
            except Exception as _at_e:
                log.warning(f"heartbeat agent_tags derive failed: {_at_e}")
        _cred_max = _credential_max_concurrent(c, credential_id)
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
        # 同时落 obs_log（跨机可见、按仓库过滤的用户面日志）——
        # worker 侧无需改动：它本来就在心跳里上报最近 WARNING+ 日志行。
        # task_id / repo_key 由 logs.ingest 从正文里抽取（形如
        # `[task t_xxx] [seq=N|issue:#M|agent:x|repo:gitcode:o/r] ...`），抽不到的行
        # 因没有仓库维度而不会出现在用户面（平台/进程类日志归 L2/L3）。
        # Issue #6492：worker 侧已在日志行上带执行上下文打标的 task_id /
        # runtime_id（旧 worker 不带 → 空/0，行为与现状一致），行内值优先；
        # runtime_id 行内缺失时：先认正文键名形态（`runtime_id=`/`engine_id=`/裸
        # `runtime=<id>`，见 logs.extract_runtime_id），再按 `[Agent:..|engine:<实例名>]`
        # 解析（双名匹配见 engine.instances.resolve_instance_id），最后退到心跳
        # runtime_ids 单值回退（多值不猜 → 0）——不猜，免得日志挂错引擎。
        _fb_rid = _log_line_rid_fallback(body.runtime_ids)
        try:
            import re as _re
            from src.domains.insight import public as _obs_public
            from src.domains.insight.observability.logs import extract_runtime_id as _extract_rid
            _engine_label = _re.compile(r"engine:([A-Za-z0-9_.\-]+)")
            _rid_by_name: dict[str, int] = {}

            def _rid_for_log(_msg: str) -> int:
                _rid = _extract_rid(_msg)
                if _rid:
                    return _rid
                _m = _engine_label.search(_msg)
                if not _m:
                    return _fb_rid
                _name = _m.group(1)
                if _name not in _rid_by_name:
                    try:
                        from src.domains.runtime.engine.instances import resolve_instance_id
                        _rid_by_name[_name] = int(resolve_instance_id(_name) or 0)
                    except Exception:
                        _rid_by_name[_name] = 0
                return _rid_by_name[_name] or _fb_rid

            _recs = [{"ts": (ll.ts or now), "level": ll.level, "component": "worker",
                      "msg": ll.message, "source": _wname or f"worker-{credential_id}",
                      "task_id": ll.task_id or "",
                      "runtime_id": (ll.runtime_id or 0) or _rid_for_log(ll.message or "")}
                     for ll in body.log_lines]
            _obs_public.ingest_logs(_recs, default_source=_wname or f"worker-{credential_id}")
        except Exception as _ole:
            log.warning(f"obs_log worker ingest failed: {_ole}")

    _declared_fields = getattr(body, "model_fields_set", ())
    if "capabilities" in _declared_fields or "worker_version" in _declared_fields:
        try:
            from src.domains.runtime.public import persist_worker_capabilities
            persist_worker_capabilities(credential_id, body.capabilities,
                                        str(getattr(body, "worker_version", "") or ""))
        except Exception as _cap_e:  # noqa: BLE001 - 能力落库失败不影响心跳
            log.warning(f"runtime_heartbeat: capability persist skipped "
                        f"credential={credential_id}: {_cap_e}")

    # 返回 worker 代码版本（仅 git commit，不含 wheels/python 指纹）
    # worker 端对比此版本号决定是否自动升级
    from src.kernel.worker_package import worker_code_version
    _latest_ver = worker_code_version()

    # 服务端判死前补偿不直接认领（认领后无执行器会悬空），而是把 bound
    # claim 的 expected 身份随本次心跳回执一次性下发给对应 runtime；新 worker 取
    # wake_claims 自行 claim_by_tag_bound/claim_bound 并执行，旧 worker 忽略未知字段。
    _wake_claims: list[dict] = []
    try:
        from src.domains.runtime.engine.local_claimer import take_directed_wake
        _wake_claims = take_directed_wake(body.runtime_ids)
    except Exception as _wce:
        log.debug(f"heartbeat: directed claim wake skipped: {_wce}")
    _wake_claim_runtimes = [int(_c.get("runtime_id") or 0) for _c in _wake_claims
                            if _c.get("task_id")]

    return {"status": "ok", "cancelled_tasks": cancelled_tasks, "latest_version": _latest_ver,
            "wake_claim_runtimes": _wake_claim_runtimes, "wake_claims": _wake_claims,
            "max_concurrent": _cred_max}


@router.get("/admin/event-bus", operation_id="runtime_event_bus", summary="Event bus debug")
def event_bus_debug(user: dict = Depends(require_jwt_only)):
    """Debug endpoint: show event bus history and listeners."""
    from src.api.event_bus import get_event_bus
    bus = get_event_bus()
    return {
        "history": bus.get_history(),
        "listeners": {k: len(v) for k, v in bus._listeners.items()},
        "total_events": len(bus.get_history()),
    }



@router.get("/admin/machine-health", operation_id="runtime_machine_health", summary="Machine health overview", description="Machine health overview for all engines: {runtime_id, name, health_score, total_tasks, failed_tasks, consecutive_failures, failure_rate, health_abnormal, health_reason, last_failure_at, ...}. Issue #498: health_abnormal/health_reason expose the unified abnormality verdict (heartbeat_lost > consecutive_failures > low_score) with small-sample exemption and failure decay self-heal.")
def machine_health_overview(user: dict = Depends(require_jwt_only)):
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
    _attach_dispatch_block(scores)
    return {"engines": scores}


@router.post("/admin/machine-health/{runtime_id}/recalc",
             operation_id="runtime_machine_health_recalc",
             summary="Recalculate runtime health score",
             description="Issue #7470 explicit recovery entry: force-recomputes the runtime health score from current heartbeat/probe state so a stuck zero-score engine recovers once its heartbeat is back; degraded (transient probe failure / concurrent occupancy) keeps the previous score. Read-only against task history, does not write the health-reset pardon point.")
@audited
def machine_health_recalc(runtime_id: int, request: Request,
                          user: dict = Depends(require_runtime_owner_or_admin)):
    """Issue #7470：0 分引擎的自愈重算入口（显式恢复）。

    与 `reset_health` 的区别：本端点只按现状强制重算，不写赦免点——用于心跳恢复后
    把粘死的 0 分立即拉回；历史失败赦免仍走 settings 的 health-reset。
    写权限与角色标签/广播开关同矩阵：tk_ 会话 403，仅凭据所有者/组织管理员/平台管理员
    （本机直连引擎任意登录用户）可触发。
    """
    from src.domains.runtime.engine.health_scorer import (
        get_health_score, metrics_machine_health_recalc)
    previous = get_health_score(runtime_id, allow_compute=False) or {}
    data = get_health_score(runtime_id, force_refresh=True)
    if not data:
        metrics_machine_health_recalc("not_found")
        raise HTTPException(status_code=404,
                            detail={"code": 404, "message": "引擎不存在"})
    metrics_machine_health_recalc("ok")
    reason = data.get("health_degrade_reason") or data.get("health_reason") or ""
    log.info(f"runtime health recalc: runtime={runtime_id} "
             f"score={data.get('health_score')} alive={data.get('heartbeat_alive')} "
             f"degraded={data.get('health_degraded')} reason={reason}")
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("engine_health_recalc", operator_id=user.get("id") or 0,
                   ip=_client_ip(request),
                   detail={"runtime_id": runtime_id,
                           "operator": user.get("username") or "",
                           "old_score": previous.get("health_score"),
                           "new_score": data.get("health_score"),
                           "reason": reason,
                           "source": "runtime_machine_health_recalc"})
    except Exception as _ae:
        log.warning(f"Runtime health recalc audit failed: rid={runtime_id}: {_ae}")
    return {"runtime_id": runtime_id,
            "health_score": data.get("health_score"),
            "heartbeat_alive": data.get("heartbeat_alive"),
            "health_abnormal": data.get("health_abnormal"),
            "health_reason": data.get("health_reason"),
            "health_degraded": data.get("health_degraded", False),
            "health_degrade_reason": data.get("health_degrade_reason", "")}


def _cache_env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v >= 0 else default
    except (TypeError, ValueError):
        return default


def _cache_env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


# machine-health 概览是前端轮询入口，逐引擎判定含 2~3 次只读查询；进程内 TTL
# 缓存收敛重复查询。健康/接活判定的秒级陈旧可接受，超期自然失效，不额外维护
# 失效钩子。
# 数值口径（平台待决策清单 / 五源占位法，非实测最终值，登记见
# docs/issue-6501/pending-values.md）：
# _DISPATCH_BLOCK_CACHE_TTL=5.0 <undecided: 需要前端轮询刷新间隔与可接受
# 陈旧度、单引擎 dispatch 查询耗时实测来收敛（TTL 内状态陈旧窗口=值本身）>
# _DISPATCH_BLOCK_CACHE_MAX=1024 <undecided: 需要单进程活跃 runtime_id
# 基数峰值测量>

# 两者保留 env override，测量数据到位后收敛最终值。
_DISPATCH_BLOCK_CACHE: dict[int, tuple[float, dict]] = {}
_DISPATCH_BLOCK_CACHE_LOCK = threading.Lock()
_DISPATCH_BLOCK_CACHE_TTL = _cache_env_float(
    "MACHINE_HEALTH_DISPATCH_CACHE_TTL", 5.0)
_DISPATCH_BLOCK_CACHE_MAX = _cache_env_int(
    "MACHINE_HEALTH_DISPATCH_CACHE_MAX", 1024)


def _attach_dispatch_block(rows: list[dict]) -> None:
    """Issue #6501：machine-health 条目补引擎侧接活判定（与认领链同尺子）。

    只读增补 ``dispatch_blocked`` / ``dispatch_block_reason`` /
    ``dispatch_block_detail``；读取异常不阻断健康概览返回本身，但判定字段按
    fail-closed 写「拒派 + health_unavailable」（与 scenes engine-status 同口径，
    不与场景页互相矛盾）。
    该端点是前端轮询入口，判定按批取数（一次引擎行 + 一次分组在跑计数 +
    一次 provider 容量快照——``runtime.public`` 注入），再按
    ``MACHINE_HEALTH_DISPATCH_CACHE_TTL``（秒，默认 5，0 关闭）缓存，
    避免每次轮询都放大成全引擎查询。
    """
    import time as _time
    try:
        from src.domains.runtime.engine.dispatch_decision import (
            evaluate_engine_dispatch_batch)
        from src.domains.runtime.public import (
            machine_health_capacity_reader)
    except Exception as _ie:  # noqa: BLE001
        # A8-2 同口径：import 失败也 fail-closed（见批量判定 except 注释）
        log.warning(f"machine-health: dispatch decision import failed: {_ie}")
        for s in rows or []:
            s.update({
                "dispatch_blocked": True,
                "dispatch_block_reason": "health_unavailable",
                "dispatch_block_detail": {"query_failed": True},
            })
        return
    _now = _time.monotonic()
    _pending: list[tuple[dict, int]] = []
    for s in rows or []:
        rid = s.get("runtime_id")
        if not rid:
            continue
        _rid = int(rid)
        if _DISPATCH_BLOCK_CACHE_TTL > 0:
            with _DISPATCH_BLOCK_CACHE_LOCK:
                _hit = _DISPATCH_BLOCK_CACHE.get(_rid)
            if _hit and (_now - _hit[0]) < _DISPATCH_BLOCK_CACHE_TTL:
                s.update(_hit[1])
                continue
        _pending.append((s, _rid))
    if not _pending:
        return
    # CS4-02：概览行即健康档（get_health_score 同源产物），按 rid 整行传入批量
    # 判定——投影键集归 dispatch_decision._health_snapshot 单一实现（CS1-14），
    # 路由层不再重列键名；判定路径不再逐引擎 SELECT。
    _health_rows = {int(s.get("runtime_id")): s
                    for s in rows or [] if s.get("runtime_id")}
    try:
        _decs = evaluate_engine_dispatch_batch(
            [_rid for _, _rid in _pending], allow_compute=False,
            provider_capacity_reader=machine_health_capacity_reader,
            health_rows=_health_rows)
    except Exception as _e:  # noqa: BLE001
        # A8-2（:40 Medium）：与 scenes engine-status 同口径 fail-closed——
        # 批量判定降级不静默缺省（否则徽章按健康分显绿，与场景页「拒派/未知」
        # 同刻互相矛盾），显式写拒派 + health_unavailable + query_failed 明细。
        log.warning(f"machine-health: dispatch decision batch failed: {_e}")
        for s, _rid in _pending:
            s.update({
                "dispatch_blocked": True,
                "dispatch_block_reason": "health_unavailable",
                "dispatch_block_detail": {"query_failed": True},
            })
        return
    for s, _rid in _pending:
        _dec = _decs.get(_rid) or {}
        _payload = {
            "dispatch_blocked": bool(_dec.get("dispatch_blocked")),
            "dispatch_block_reason": _dec.get("dispatch_block_reason") or "",
            "dispatch_block_detail": _dec.get("dispatch_block_detail") or {},
            # worker（凭据）维度 active/max 与认领链同尺子暴露。
            "worker_active": _dec.get("worker_active"),
            "worker_max_concurrent": _dec.get("worker_max_concurrent") or 0,
        }
        if _DISPATCH_BLOCK_CACHE_TTL > 0:
            with _DISPATCH_BLOCK_CACHE_LOCK:
                if len(_DISPATCH_BLOCK_CACHE) >= _DISPATCH_BLOCK_CACHE_MAX:
                    _DISPATCH_BLOCK_CACHE.clear()
                _DISPATCH_BLOCK_CACHE[_rid] = (_now, _payload)
        s.update(_payload)


@router.get("/admin/machine-health/{runtime_id}", operation_id="runtime_machine_health_detail", summary="Single runtime health detail", description="Health detail for a single engine. Issue #498: includes health_abnormal/health_reason (unified verdict), failed_tasks_effective (decayed-window failures) and last_failure_at for self-heal observability. Issue #6770: a worker session (tk_) reads only the runtime its own task runs on. Issue #6831: the payload now states its counting caliber — stats_window_days / stats_window_start / counted_statuses / excluded_failure_categories — and last_failure_task_id, so health.total_tasks and last_failure_at can be reconciled with the enumerable task rows (the task list view is unfiltered by task status and includes rows outside the health window).")
def machine_health_detail(runtime_id: int, user: dict = Depends(require_runtime_read)):
    """获取单个引擎的健康度详情。

    Issue #1104（契约 AT-RNT-52）：详情语义——不存在的 runtime_id 返回 404
    （统一错误结构），不再回退 get_health_score 现算通路返回 200 全量结构。
    Issue #6770：worker 会话先校验目标 runtime 与会话自身任务一致（跨 runtime → 403），
    再走存在性校验，避免会话 token 读他机健康。
    Issue #6831：force_refresh 现算路径回带统计口径字段（窗口/计入终态/排除类别）
    与 last_failure_task_id；`last_failure_at` 取「按 completed_at DESC 的连败链首个
    失败行」，新近已有成功终态时可能为空，与任务列表行不是同一选择口径。
    """
    ensure_session_runtime_read(user, runtime_id)
    with _domain_cursor("runtime") as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=?", (runtime_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail={
                "code": 404, "message": "runtime not found"})
    from src.domains.runtime.engine.health_scorer import get_health_score
    from src.domains.runtime.engine.instances import runtime_instance_name
    data = get_health_score(runtime_id, force_refresh=True)
    data["engine_name"] = runtime_instance_name(runtime_id)
    _attach_dispatch_block([data])
    return data


@router.post("/admin/batch-recover", operation_id="runtime_batch_recover", summary="Batch recover stale tasks")
@audited
def batch_recover_stale_tasks_api(user: dict = Depends(require_jwt_only)):
    """Manually trigger batch stale task recovery (Phase 5)."""
    from src.domains.runtime.engine.service import batch_recover_stale_tasks
    result = batch_recover_stale_tasks()
    return result


class RuntimeClaimBody(BaseModel):
    """v3.0：worker 能力动态声明（零落库）——claim 每次携带"""
    # 原子校验目标任务身份，未命中返回无任务，绝不回退 FIFO。
    supports_obs_url: bool = False
    prefer_fallback: bool = False
    expected_task_id: str = ""
    expected_event_seq: int = 0
    # 允许接管当前 stage 的 queued 节点（占位 task）。
    # 默认 false：placeholder 对 claim_by_tag 不可见，行为与现状一致。
    allow_queue: bool = False
    # 长轮询 hold 上限（秒）。缺省 0 = 立即返回，旧 worker 行为不变。
    wait_seconds: float = 0.0

    @model_validator(mode="after")
    def _expected_pair(self):
        if bool(self.expected_task_id) != bool(self.expected_event_seq):
            raise ValueError(
                "expected_task_id and expected_event_seq must be provided together")
        return self


# hold 期间按此周期重新查询队列，每次查询独立释放锁后再等待。
# 3s 沿用 CLOUD_WORKER_POLL_INTERVAL 的既有轮询节奏（cloud_worker.py 默认值）。
RUNTIME_CLAIM_HOLD_RECHECK_SECONDS = 3.0
# hold 硬上限 = 2× worker 默认 hold（RUNTIME_CLAIM_WAIT_SECONDS 默认 30）：够把 hold 调到
# 60s 而不必改服务端，同时远低于网关 proxy_read_timeout（deploy/nginx-grape.conf 的 300s）。
RUNTIME_CLAIM_MAX_WAIT_SECONDS = 60.0


def _claim_wait_seconds(body: RuntimeClaimBody | None) -> float:
    """请求的 hold 秒数：缺省/脏值 → 0，并夹到服务端上限。"""
    if body is None:
        return 0.0
    try:
        requested = float(getattr(body, "wait_seconds", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(requested, RUNTIME_CLAIM_MAX_WAIT_SECONDS))


def _claim_has_work(resp) -> bool:
    return bool(isinstance(resp, dict) and (resp.get("task") or resp.get("scan_request")))


async def _claim_with_hold(attempt, wait_seconds: float):
    """在 wait_seconds 内重复尝试领取；无任务时异步让出，到期返回空。

    attempt 每次独立查询并领取——hold 不持有 db_lock，也不占用 anyio 线程：
    等待走 asyncio.sleep，查询走 to_thread，二者不叠加阻塞。
    """
    if wait_seconds <= 0:
        return await attempt()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        resp = await attempt()
        if _claim_has_work(resp):
            return resp
        remaining = deadline - loop.time()
        if remaining <= 0:
            return resp
        await asyncio.sleep(min(RUNTIME_CLAIM_HOLD_RECHECK_SECONDS, remaining))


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
    # 引擎行在 runtime 域（注册/心跳写 runtime 库），必须按域取连接；
    # 用进程库（mgmt）查 → runtime 库的引擎恒 404。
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
            # check_repo_access 契约：有权 → return None；无权 → raise HTTPException(403)。
            # 不得当布尔判定——`if check_repo_access(...)` 会把成功的 None 当 False，
            # 仓库托管人恒落 403（aw11 E-02 实测：托管人账号保不了 s2 云引擎的场景标签）。
            check_repo_access(user, repo_key)
            return
        except Exception:
            pass
        raise HTTPException(status_code=403, detail={"code": 403, "message": "仅仓库托管人可修改该引擎配置"})


def _require_runtime_owned(runtime_id: int, credential_id: int) -> None:
    """Issue #520：校验 runtime 归属当前 rta_ 凭据（agent_runtimes.credential_id）。

    他人 runtime_id → 403（fail-closed，不泄露任务信息）。

    agent_runtimes 归 runtime 域：mgmt 进程主库没有这张表（三库拓扑 1146），
    校验走域游标——单库拓扑回落分支仍持 db_lock，锁序与同文件其它 runtime 域查询一致。
    """
    # 生产端点由 _require_credential 保证 credential_id>0；<=0 仅出现在
    # legacy/单测脚手架（无凭据上下文的历史 runtime），此时不做归属判定。
    try:
        _cid = int(credential_id or 0)
    except (TypeError, ValueError):
        _cid = 0
    if _cid <= 0:
        return
    with _domain_cursor("runtime") as c:
        c.execute("SELECT 1 FROM agent_runtimes WHERE id=? AND credential_id=?",
                  (runtime_id, _cid))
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
        # stale skill_id → 回退按名字解析（沿用任务口径）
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
            # [rebase 并入 2026-11-12] 基线 ：skill 按名未命中 → 按 agent_type 回退
            # 官方检查器（worker 无库，服务端解析后以 skill_fallback 下发：名字 + id，
            # worker 物化其 zip 并提示 `grape skills detail --skill_id <id>`）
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
    """把仓内技能的 scope/归属/注册路径随 claim 载荷下发。

    worker 侧 ``get_skill_by_id`` 依赖服务端 mgmt DB，远程 worker 空库解析失败 →
    来源行与漂移校验拿不到 scope。服务端在 claim 时已持库，解析后写入 task 载荷，
    worker 以载荷兜底，避免来源字段缺失。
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
async def runtime_claim(runtime_id: int, request: Request, body: RuntimeClaimBody | None = None,
                        credential_id: int = Depends(_require_credential)):
    """按 runtime_id 拉取队首任务或 null（确定路由 D3 + 串行槽 D9）。

    v3.0：能力声明（supports_obs_url/prefer_fallback）动态携带；
    任务附 skill_obs_url（claim 现签预签名 URL）——prefer_fallback
    worker 直接给 mode=server-fetch（跳过 URL 直连尝试）。

    Issue #520：body 成对携带 expected_task_id/expected_event_seq 时透传服务层，
    在 db_lock 临界区内原子校验目标身份（未命中返回无任务，不回退 FIFO）；
    未提供 expected 保持原 FIFO 路径零改动（旧客户端零影响）。

    Issue #7186：body.wait_seconds > 0 时改长轮询（hold），无任务则到期返回空。
    """
    async def _attempt():
        return await asyncio.to_thread(_claim_once, runtime_id, request, body, credential_id)

    return await _claim_with_hold(_attempt, _claim_wait_seconds(body))


def _claim_once(runtime_id: int, request: Request, body: RuntimeClaimBody | None,
                credential_id: int):
    # P1-1（2026-12-19）：claim 入口必须与 claim-bound 同口径校验 runtime 归属，
    # 否则持有任意有效 rta_ 的 worker 可代领他人引擎名下任务。
    _require_runtime_owned(runtime_id, credential_id)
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
    # 这条端点是 agent 每次 claim 前的必经之路，不能和进程内长查询抢同一把 db_lock：
    # sweeper / recover-orphans 持锁做批量扫描时，/tags、心跳、/messages 会一起排队到
    # socket 超时（实测表现为「engine probe ok 但 claim 一直超时、任务永远 queued」）。
    # 三库拓扑走 runtime 域独立连接；单库/测试拓扑没有分域 DSN，回落进程主库 + db_lock。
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


# ===== env 组装（LLM 凭据注入）异常处理拆分 =====
# 瞬态服务端异常（db_lock 超时 / schema 漂移 / select_llm_cred 异常）此前被
# catch-all 压成通用「环境准备失败」，与「用户真缺 LLM 凭据」混淆且失败现场
# 无 task_id/异常类型不可检索。拆分后：
# - except 分支按子阶段结构化记录（task_id + 异常类名 + 子阶段），落
# log.error + report_messages（task_messages/agent_logs 可按 task_id 检索）；
# - 返回语义拆分：真缺凭据 → LLM_CRED_MISSING（文案不变）；组装异常 →
# env_error + ENV_ASSEMBLY_*（db_lock 类先短退避重试一次再判失败）。

ENV_ASSEMBLY_DB_LOCK = "ENV_ASSEMBLY_DB_LOCK"
ENV_ASSEMBLY_INTERNAL = "ENV_ASSEMBLY_INTERNAL"
LLM_CRED_MISSING = "LLM_CRED_MISSING"

# 子阶段名 → 兼容阶段名（llm_cred_stage 下发值）。
# 两套命名在日志/告警侧并存：4767 用具体环节，4783 用分布阶段。
_LLM_STAGE_ALIAS = {
    "runtime_engine_lookup": "runtime_lookup",
    "provider_scope_resolve": "scope_route",
    "select_llm_cred": "cred_select",
}

# db lock 家族判定（SQLite / MySQL 方言文案均覆盖）——命中即可短退避重试。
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
            with _runtime_cursor() as _ri_c:
                _ri_c.execute(
                    "SELECT r.runtime_info FROM agent_tasks t "
                    "LEFT JOIN agent_runtimes r ON t.runtime_id=r.id "
                    "WHERE t.id=?",
                    (task_id,),
                )
                _ri_row = _ri_c.fetchone()
            if _ri_row and _ri_row[0]:
                try:
                    _ri = json.loads(_ri_row[0])
                    engine_type = _ri.get("engine_type", "") or ""
                except Exception:
                    pass

            # [repo-llm-credential 用户裁定 2026-10-30] 按沙箱平台凭据 scope 路由来源：
            # 引擎所在 Provider 的关联凭据 scope=global/repo → 仓库 LLM 凭据（仓库资产；
            # global 暂走仓库——组织界面就绪后迁移）；scope=user → 用户 LLM 凭据（原行为）。
            # 跨级零回退；取不到返回 llm_cred_missing 让 worker 不建箱、任务 fail 带指引
            # （spec A——消灭「静默跳过引擎死半路」盲区）。
            _stage = "provider_scope_resolve"
            _llm_mode, _llm_repo_key = "user", ""
            try:
                # 原来是四表 JOIN 且用 json_extract（SQLite 方言）—— 三库/MySQL 下必然失败，
                # 一直被 except 吞掉等于从未生效。改为分步读 + Python 解析 JSON。
                # [2026-12-22] 推导下沉到 runtime.agents.llm_availability.resolve_llm_scope：
                # claim 资格闸与 env 组装共用同一份实现，避免两侧口径漂移
                # （闸门说「没配置」、env 组装又说「有」）。
                from src.domains.runtime.agents.llm_availability import resolve_llm_scope
                with db_lock:
                    c = db.cursor()
                    c.execute("SELECT runtime_id FROM agent_tasks WHERE id=?", (task_id,))
                    _t_row = c.fetchone()
                    _rid_scope = int((_t_row[0] if _t_row else 0) or 0)
                    _scope = resolve_llm_scope(c, _rid_scope, task_repo_key or "")
                _llm_mode = str(_scope.get("mode") or "user")
                _llm_repo_key = str(_scope.get("repo_key") or "")
            except Exception:
                pass

            _stage = "select_llm_cred"
            from src.domains.runtime.agents.sandbox.llm_cred_selector import select_llm_cred_ex
            with db_lock:
                c = db.cursor()
                _llm_row, _cred_source = select_llm_cred_ex(
                    c, user_id, engine_type, mode=_llm_mode, repo_key=_llm_repo_key)
            if _llm_row:
                env["_LLM_PROVIDER"], env["_LLM_API_KEY"], env["_LLM_BASE_URL"], env["_LLM_MODEL"] = _llm_row
                env["llm_cred_source"] = _cred_source or _llm_mode
                env["llm_scope"] = _llm_mode
                return None
            # spec A：显式失败标记 + 指引（worker 据此不建箱）
            # 真缺凭据路径文案与行为不变，仅新增 error_code 供终态回填。
            # 2026-12-16：global 场景只允许系统凭据，失败提示改指向管理台，禁止引向用户设置。
            _src_zh = "仓库设置" if _llm_mode == "repo" else ("管理台 → 系统 LLM 凭据" if _llm_mode == "global" else "用户设置")
            _source_out = "repo" if _llm_mode == "repo" else ("system" if _llm_mode == "global" else "user")
            _level = "系统级" if _llm_mode == "global" else ("仓库级" if _llm_mode == "repo" else "个人级")
            return {"llm_cred_missing": True, "llm_cred_source": _source_out,
                    "error_code": LLM_CRED_MISSING,
                    "llm_cred_hint": f"缺少 LLM 凭据：该任务使用{_level}沙箱平台，"
                                     f"请在【{_src_zh}】为引擎 {engine_type or 'common'} 配置后重试"}
        except Exception as _e:
            # 组装异常不再被吞成「凭据不可读」——按子阶段结构化记录
            # （task_id + 异常类名 + error_code），异常原文（可能含 schema/表名）只进
            # 服务端日志与 task_messages，不进用户文案。
            _code = _classify_env_assembly_exc(_e)
            _record_env_assembly_failure(task_id, _stage, _e, _code)
            if _code == ENV_ASSEMBLY_DB_LOCK and _attempt == 0:
                _attempt += 1
                log.info(f"task_env: env assembly db lock retry task_id={task_id} "
                         f"attempt={_attempt} backoff={_backoff}s")
                _time.sleep(_backoff)
                continue
            # [] 结构化巡检行：专用异常携带 task_id/注入阶段/异常类型，
            # 前缀保持 llm_cred_missing 便于既有告警规则继续匹配，cause 只取类型名。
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


from src.kernel.env_values import env_flag_on as _broker_env_flag_on


def _apply_broker_token_server_side(env: dict, task_id: str, engine_type: str) -> bool:
    """[llm-broker §6.4.5 换票前移服务端] broker=on 时在 env 下发前换票+签发。

    信任链原则（演进文档 2026-11-27 §6.4.5，2026-12-04 裁定）：真实 key 只经
    grape 服务端进程内存，一次不进 worker——被篡改的 worker（用户可自装）拿到的
    env 里 `_LLM_API_KEY` 从一开始就是票据形态。

    - 开关判定在服务端（本进程 env），worker env 的 GRAPE_LLM_BROKER 不再是生效变量；
    - 签发由本函数完成（此前 worker 经 WorkerServices 回调服务端，多一次往返）；
    - env 打 `GRAPE_LLM_BROKER_ENABLED=1` 标记：worker 侧防御层据此校验
      （见 cloud_worker：见真实 key 且带标记 → fail-closed 上报）。
    - 失败语义与旧 worker 路径一致：票据签发失败 = llm_cred_missing（env_error），
      不下发真实 key 兜底。
    """
    from src.domains.runtime.agents.sandbox.llm_broker import (
        apply_broker_env, broker_enabled)
    if not broker_enabled():
        return False
    if not env.get("_LLM_API_KEY"):
        return False
    server_url = env.get("GRAPE_SERVER_URL", "")
    # 数据面形态的唯一权威是 DB 单行表（阶段 1 P4，管理台可切）；表缺失才回退 env。
    # 这里必须**不**回退 server_url（P0.5-1）：external 未配 URL 时若回退，票面会指回
    # 主控自己的 /api/llm-proxy/（worker 进程也挂着同一 router）——第五进程零流量，
    # 日志却一切正常。真 fail-closed：reason 非空即拒签。
    from src.domains.runtime.llm_broker_settings import resolve_target
    try:
        mode, target, reason = resolve_target(server_url)
    except Exception as _e:
        # 形态表读失败（库抖动/迁移未跑）：不猜形态，直接拒签并留痕。
        # 宁可让任务以 llm_cred_missing 失败，也不要签出一张指向不明后端的票。
        log.error(f"task_env: llm broker settings unreadable task={task_id}: {_e} — fail closed")
        return False
    if reason == "off":
        # 直连形态：env 保留真实 key/上游地址原样下发，不签票、不挂中转标记。
        # 返回 True = "env 可以下发"（已换票 或 直连），调用方不得当成签发失败。
        log.info(f"task_env: llm broker mode=off → direct (real key passed through) task={task_id}")
        return True
    if not target and not reason:
        # embedded 但本任务 env 未带 server_url：再问一次服务端 server env
        try:
            from src.kernel.prompt_builder import resolve_task_server_env as _rtse
            _m2, target, reason = resolve_target(_rtse().get("GRAPE_SERVER_URL", ""))
        except Exception:
            target = ""
    if reason or not target:
        log.error(f"task_env: llm broker on but dataplane target unresolvable task={task_id} "
                  f"mode={mode} reason={reason or 'empty target'} — fail closed")
        return False
    from src.domains.runtime.agents.sandbox.token import TokenIssueError, issue_proxy_token
    try:
        proxy_token = issue_proxy_token(task_id, engine_type or "worker")
    except TokenIssueError as _e:
        log.error(f"task_env: proxy token issue failed task={task_id}: {_e}")
        return False
    if apply_broker_env(env, proxy_token, target, task_id):
        env["GRAPE_LLM_BROKER_ENABLED"] = "1"
        log.info(f"task_env: llm broker applied server-side task={task_id} (key swapped for token)")
        return True
    return False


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
    # fail-closed 对象级授权——先于任何 env 组装/密钥读取。
    ensure_task_access(task_id, credential_id)
    import json as _json
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.engine.service import _collect_server_env
    with db_lock:
        c = db.cursor()
        c.execute("SELECT user_id, account, repo_key FROM agent_tasks WHERE id=?", (task_id,))
        row = c.fetchone()
    if not row:
        # ensure_task_access 已对任务不存在抛 404；此处仅覆盖校验后瞬态删除的竞态
        raise HTTPException(status_code=404, detail="not found")
    user_id, account, task_repo_key = row[0] or 0, row[1] or "", row[2] or ""
    env = _collect_server_env(user_id, account)
    _task_runtime_id = 0
    _task_agent_type = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT runtime_id, agent_type FROM agent_tasks WHERE id=?", (task_id,))
            _r = c.fetchone()
            _task_runtime_id = (_r[0] or 0) if _r else 0
            _task_agent_type = (_r[1] or "") if _r else ""
    except Exception:
        pass
    # worker 执行前重拉任务 env 时，按任务 runtime 下发三面基址，
    # 覆盖历史任务/旧快照（此前只下发凭据，旁路路径仍可能缺 GRAPE_A2A_BASE_URL）。
    try:
        from src.kernel.prompt_builder import resolve_task_server_env
        env.update(resolve_task_server_env(_task_runtime_id))
    except Exception as _base_e:
        log.warning(f"runtime_task_env service base resolve failed for task={task_id}: {_base_e}")
    # 会话 token 与 shell 环境快照同步——valid 时复用快照 token，
    # 失效/轮换时签发新 token 并回写 agent_tasks.env_extra，随后返回给 worker。
    # 只同步 GRAPE_SESSION_TOKEN，不覆盖任务快照中的其它显式 env
    # （如 GRAPE_CLI_MODE），避免超出 Spec 范围改变 CLI 作用域语义。
    from src.domains.runtime.engine.service import sync_task_session_token
    session_token = sync_task_session_token(task_id)
    if session_token:
        env["GRAPE_SESSION_TOKEN"] = session_token
    # 跨场景转交后，任务快照中的 GRAPE_SCENE_ID 可能仍是源场景；
    # 执行前按 Issue 当前归属场景（issues detail.scene_id 同源）校正，PR 订阅任务保留订阅语义。
    try:
        from src.domains.runtime.pipeline.event_pipeline import reconcile_task_scene_env
        reconcile_task_scene_env(task_id, env)
    except Exception as _scene_e:
        log.warning(f"runtime_task_env scene reconcile failed for task={task_id}: {_scene_e}")

    # 2026-12-19 worker 侧解密收敛：把任务 env 快照（env_extra）解出来随 /env 下发。
    # 必须放在 sync_task_session_token 之后：token 轮换会回写 env_extra，早解密会下发旧 token。
    _env_extra_included = False
    _ee_env: dict = {}
    try:
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra_with_status
        with db_lock:
            c = db.cursor()
            c.execute("SELECT env_extra FROM agent_tasks WHERE id=?", (task_id,))
            _er = c.fetchone()
        _raw_ee = (_er[0] if _er else "") or ""
        if _raw_ee:
            _ee_env, _ee_status = decrypt_env_extra_with_status(
                _raw_ee, task_id=task_id, row_kind="agent_tasks",
                plaintext_policy="report", credential_id=credential_id)
            if isinstance(_ee_env, dict) and not _ee_status:
                # 不直接并进 env：/env 仅含本次新鲜 env；快照由 worker 自行合并（契约）。
                _env_extra_included = True
            else:
                _ee_env = {}
    except Exception as _ee_err:  # noqa: BLE001 - 合并不成不影响既有 env 组装
        log.warning(f"runtime_task_env: env_extra merge failed task={task_id}: {_ee_err}")
    # 任务环境组装是默认未绑定场景（engine_runtime_ids=[]）的实际执行点——
    # 派发期池为空时 reconcile 无法确定目标，这里按任务的真实 runtime 把节点声明合并进
    # desired_plugins，覆盖默认配置。失败不阻断 env 下发。
    _scene_6913 = str(env.get("GRAPE_SCENE_ID") or "").strip()
    if _scene_6913 and _task_runtime_id:
        try:
            from src.domains.runtime.engine.plugin_state import reconcile_declared_plugins
            reconcile_declared_plugins(
                [_task_runtime_id], _scene_6913, repo_key=task_repo_key,
                agent_type=_task_agent_type, user_id=str(user_id or 0))
        except Exception as _plg_e:  # noqa: BLE001 - 插件 reconcile 失败不得阻断任务执行
            log.warning(f"runtime_task_env plugin reconcile failed for task={task_id}: {_plg_e}")

    # ── LLM 凭据注入（i7 runtime.py:1060-1123 段恢复，canonical import）──
    # 组装段拆到 _assemble_llm_credentials——except 分支按子阶段
    # 结构化记录（可按 task_id 检索），真缺凭据（LLM_CRED_MISSING，文案不变）
    # 与组装异常（env_error + ENV_ASSEMBLY_*）返回语义分离。
    # 异常分支仍下发 llm_cred_stage/llm_cred_cause（由 helper 内
    # LLMCredentialInjectionError 统一产出），worker 据此对 env_error 有限重试。
    _llm_payload = _assemble_llm_credentials(env, task_id, user_id, task_repo_key)
    if _llm_payload is not None:
        return {"env": env, "env_extra_included": _env_extra_included, "env_extra_plain": _ee_env, **_llm_payload}
    # [llm-broker §6.4.5 换票前移服务端] 注入成功后、下发前完成换票——真实 key
    # 不出服务端进程；签发失败=env_error（不 fallback 直连，worker 侧有重试语义）。
    _engine_type = ""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT r.runtime_info FROM agent_tasks t "
                      "LEFT JOIN agent_runtimes r ON t.runtime_id=r.id WHERE t.id=?",
                      (task_id,))
            _ri = c.fetchone()
        if _ri and _ri[0]:
            _engine_type = json.loads(_ri[0]).get("engine_type", "") or ""
    except Exception:
        pass
    # broker=on 时换票/签发失败不得下发真实 key：cloud_worker 见 llm_cred_missing 直接
    # fail-closed；本地 agent 拿不到 key 也无法直连。非敏感元数据（provider/model/base）
    # 保留，便于定位。
    _broker_requested = (
        os.environ.get("GRAPE_LLM_BROKER", "").lower() in ("on", "1", "true")
        or _broker_env_flag_on(env.get("GRAPE_LLM_BROKER_ENABLED")))
    if not _apply_broker_token_server_side(env, task_id, _engine_type):
        if _broker_requested and env.get("_LLM_API_KEY"):
            env.pop("_LLM_API_KEY", None)
            return {"env": env, "env_extra_included": _env_extra_included, "env_extra_plain": _ee_env, "llm_cred_missing": True, "llm_cred_source": "env_error",
                    "env_error": True, "error_code": "LLM_BROKER_TOKEN_ISSUE_FAILED",
                    "llm_cred_hint": "任务环境准备失败（LLM broker 票据签发阶段），请查看平台日志后重试"}
    return {"env": env, "env_extra_included": _env_extra_included, "env_extra_plain": _ee_env}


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
    # 归域：与 _load_autopilot_custom_fields 同 owner 域口径，
    # 读 agent_tasks 走 runtime 域连接（scan_pgconn 棘轮项）。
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
        # autopilot 合成 issue 的 default 场景回退是伪配置：任务侧 custom_fields
        # 才是权威来源（QA 复审 Spec-High）。autopilot 来源直接跳过场景解析。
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
    # autopilot 任务无场景：configured 必须来自任务侧 custom_fields，避免误报未配置。
    # 历史 autopilot 行的 issue_id 可能不是 autopilot-* 合成键，默认场景回退会解析出
    # 非空 scene_fields；此时若仍有关联 agent_task_id，任务侧配置才是权威来源。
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
        # 任务侧权威：不掺入只配置在场景里的字段，避免误报 not_configured。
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
        # 配置来源读取失败时，未配置/注入丢失结论不可信 → 标 unknown，不谎报。
        # env 解密失败时 injection_lost 也是伪结论（env 只是读不到，不是没注入）。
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
    """认领高频路径：async 包装，避免与长请求争线程池。

    Issue #7186：body.wait_seconds > 0 时在 hold 窗口内重复尝试，无任务到期返回空。
    """
    async def _attempt():
        return await asyncio.to_thread(_claim_by_tag_impl, runtime_id, tag, body, credential_id)

    return await _claim_with_hold(_attempt, _claim_wait_seconds(body))


def _claim_by_tag_impl(runtime_id: int, tag: str,
                       body: "RuntimeClaimBody | None", credential_id: int):
    """Claim task by tag + scope isolation (event-dispatch-redesign-v2.md 2.4).

    Workers with engine tags can claim tasks matching their tag and scope.
    [P1-1 2026-12-19] 入口先校验 runtime 归属（与 claim-bound 一致）。
    """
    _require_runtime_owned(runtime_id, credential_id)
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


# ===== claim-by-uid 协议 v2 端点（双端点并存期）=====
# 设计（docs/issue-868/claim-by-uid-v2-protocol-spec.md §2.1 勘误后口径）：
# - v2 路由只做寻址键转换（uid → runtime_id），随后**直接调用 v1 路由函数**，
# 服务层逻辑与 v1 完全共用（语义零漂移）；
# - uid 命中 → 按该引擎行认领；uid 失效 + body.runtime_id 命中 → 回退 id 认领
# （并存期兜底）；双失效 → 404 UNKNOWN_ENGINE_UID（绝不静默 200 空任务）；
# - v1 端点保留不变（旧 worker 唯一路径），v1 流量归零后阶段 5 统一下线。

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

    agent_runtimes 归 runtime 域（同 _require_runtime_owned：mgmt 进程主库 1146），走域游标。
    """
    uid = (engine_uid or "").strip().lower()
    with _domain_cursor("runtime") as c:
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
        allow_queue=body.allow_queue,
        wait_seconds=body.wait_seconds)


def runtime_claim_v2(engine_uid: str, body: RuntimeClaimBodyV2 | None = None,
                     credential_id: int = 0,
                     request: Request = None):  # type: ignore[assignment]
    """Issue #1011 v2 claim（单次领取核心）：按 engine_uid 认领（uid 失效回退 runtime_id）。

    寻址键转换后直接调 v1 单次领取（服务层语义零漂移）；
    payload 与 v1 一致双带 id+uid 三键（engine_uid/engine_name_snapshot/pool_engine_uids）。

    v1 单次签名是 (runtime_id, request, body, credential_id)，这里必须把 request 原样透传：
    缺参时位置参数错位（body 收到 credential_id 这个 int），每次 uid claim 都 500
    `'int' object has no attribute 'expected_task_id'`，引擎只能退回 claim-by-tag。
    request 放在末位并允许 None：单元测试直接调用本函数时不传 Request，
    `_request_base_url(None)` 返回空串，不影响认领语义。

    Issue #7186：HTTP 长轮询入口是 runtime_claim_v2_http；本函数保持同步单次领取，
    供路由直调测试与 bound 复用。
    """
    rid = _resolve_runtime_by_uid(engine_uid, body.runtime_id if body else 0, credential_id)
    return _claim_once(rid, request, _claim_body_v1(body), credential_id)


@router.post("/runtimes/uid/{engine_uid}/tasks/claim")
async def runtime_claim_v2_http(engine_uid: str, body: RuntimeClaimBodyV2 | None = None,
                                credential_id: int = Depends(_require_credential),
                                request: Request = None):  # type: ignore[assignment]
    """Issue #1011 v2 claim HTTP 入口；Issue #7186 在此叠加长轮询 hold。"""
    async def _attempt():
        return await asyncio.to_thread(runtime_claim_v2, engine_uid, body,
                                       credential_id, request)

    return await _claim_with_hold(_attempt, _claim_wait_seconds(body))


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
    # （stale 刷屏治理）：stale 段由每 uid 一条 WARNING 改为
    # 一次性 ERROR + 按 (uid, credential_id) 窗口限频；每次失效照常计入
    # grape_runtime_v2_stale_uid_total{source="heartbeat"}，同请求携带的
    # body.runtime_ids 尽力关联到报告（/runtimes 详情的 stale 标记来源）。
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
    # （心跳丢失可观测）：stale_uids 非空且无 runtime_ids 回退 →
    # 本次心跳的引擎状态整体丢弃（响应虽回 engine_uids_stale 计数，但此前
    # 无指标/日志，SRE 只能靠日志行数发现）。显式计数
    # grape_runtime_v2_heartbeat_uid_lost_total + 按凭据限频 ERROR。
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
                           # v2 必须同步透传一手错误帧，否则按 uid 上报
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
                       error_code=body.error_code, task_errors=body.task_errors)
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
    # [ghost-running] Receipt state-machine guard:
    # 1) a terminal task must never be flipped back to running by a late receipt;
    # 2) the task must still be bound to an engine owned by this credential
    # (a requeued task has runtime_id=0, so a stale receipt is rejected instead
    # of leaving a running row with no engine and no started_at);
    # 3) running with started_at set -> idempotent return for worker retries.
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
    # [] 同口径归属校验：按 task_id 写任务消息同样要求凭据归属。
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if task and task.get("status") in ("failed", "cancelled", "completed"):
        raise HTTPException(status_code=410, detail={"code": 410, "message": f"task already {task.get('status')}"})
    # 自动修复：worker 上报了消息说明已在执行，但 task_start 可能调用失败
    # 导致 status 仍为 queued/dispatched → 自动更新为 running
    # 竞态守卫（PR !2367 E2E 发现）：刚被 force 回队的任务处于保护窗口
    # （容量预检排队），此时到达的 worker 消息是回队前的滞后批——翻回 running 不写
    # started_at 会让 claim 永不重认领（永久僵尸）。宁可迟转（窗口 60s 后照常翻转），
    # 不可卡死。
    _requeue_guarded = False
    if task and task.get("status") == "queued":
        try:
            _requeue_guarded = service.recently_force_requeued(task_id)
        except Exception as _ge:
            log.warning(f"auto-fix: requeue guard check failed for {task_id}: {_ge}")
    # [ghost-running] 同一处必须带归属校验：重派已复位 runtime_id=0 的任务，
    # 迟到的 messages 回执不得把 queued 刷成 running（会留下无引擎/无 started_at
    # 的幽灵行）；拒绝时只记一条 WARNING，消息照常落库。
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
    # （QA 复审 Spec #1）：批次回执带 seq 范围——只对 dict 消息预留/计数
    # （service.report_messages 跳过非 dict，不消耗 seq，计入即假回执）；同步兜底路径
    # 直接采用实际落库回执，异步路径返回预约范围（实际范围以服务端落库日志为准）
    _count = sum(1 for m in (body.messages or []) if isinstance(m, dict))
    _seq_start = service.peek_next_seq(task_id)
    # 2026-12-01 db_lock 排队事故：任务行已在上面读到，透传复用（同步兜底不再二次读）。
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
    # Prometheus 埋点(与台账同源,保留供外部 Prometheus 抓取)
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
        # client 旧版未带 run_token：仅在任务活动态放行，已终态幂等，其它状态保守拒绝
        pass
    else:
        _guard = service.validate_run_token(task, body.run_token)
        if _guard == "stale":
            raise HTTPException(status_code=409, detail={"code": 409,
                                                         "message": "stale report (run_token mismatch), task likely requeued or rerun"})
    _usage = {"session_id": body.session_id, "work_dir": body.work_dir, "engine": body.engine,
              # 零产出判非成功的 worker 侧证据（complete_task 消费）
              "write_denied": bool(body.write_denied)}
    service.set_task_signal(task_id, "stream_ended")
    # worker 上报的 turn/stream 级 error 帧透传收口，作为 failure_info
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
    # [] 同口径归属校验：任务终态写入按 task_id，跨归属 fail 404。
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
        # [ghost-running] 不带 run_token 的回执（旧 worker）也可以把「另一台引擎正在执行」
        # 的任务判死：worker 把 task_start 的 409 当网络失败，3 次重试后调 fail 且不带
        # run_token，空 token 又跳过上面的 stale 校验 → 迟到回执方打穿新执行。
        # 这里补一道归属门：仅当任务仍归属调用方凭据下的引擎才接受「空 token 的 fail」。
        # 旧 worker 收到 409 只会重试几次后放弃，任务行不受影响（对比：误判死不可逆）。
        if str(task.get("status") or "").strip().lower() == "running":
            _fail_owned, _fail_why = service.task_owned_by_credential(task_id, credential_id)
            if not _fail_owned:
                log.warning(f"fail rejected: task={task_id} running on another engine "
                            f"credential_id={credential_id} reason={_fail_why}")
                raise HTTPException(status_code=409,
                                    detail={"code": "task_superseded",
                                            "message": f"fail rejected for a task running on "
                                                       f"another engine ({_fail_why})"})
    # 透传 worker 上报的真实 exit_code（旧硬编码 1 → 死 session 检测的"连续3次负数"
    # 永不触发，坏指针清不掉）；旧 worker 不传则默认 -1，与 fail_task 签名一致。
    # error_code（LLM_CRED_MISSING / ENV_ASSEMBLY_*）一并透传，供
    # fail_task 回填 task_errors 与 failure_info。
    # error 帧一并透传，fail_task 从中取结构化 error_kind 判恢复。
    service.fail_task(task_id, body.error or body.failure_reason or "unknown error",
                      exit_code=body.exit_code, error_code=body.error_code,
                      task_errors=body.task_errors)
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
    # [] 同口径归属校验：requeue 改写任务状态，跨归属请求 404。
    ensure_task_access(task_id, credential_id)
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "task not found"})
    ok = service.requeue_task(task_id, force=bool(body.force),
                              expect_started_at=body.run_token or None,
                              queue_wait=str(body.queue_wait or ""),
                              session_conflict=bool(body.session_conflict))
    return {"status": "requeued", "recycled": ok}


def _owned_active_task_ids(c, runtime_id: int, task_ids) -> set:
    """活跃白名单裁剪：只保留该 runtime 名下的任务（P1-2）。

    白名单来自请求体（调用方自报），若不校验归属，可把他人任务 id 塞进本 runtime
    的白名单——虽不影响他人行，但会让状态语义/排障口径失真。仍以 runtime_id 为
    唯一作用域，绝不放宽 SELECT。
    """
    _ids = [str(x) for x in (task_ids or []) if x]
    if not _ids:
        return set()
    _ph = ",".join("?" * len(_ids))
    c.execute(f"SELECT id FROM agent_tasks WHERE runtime_id=? AND id IN ({_ph})",
              (int(runtime_id), *_ids))
    return {str(r[0]) for r in (c.fetchall() or [])}


@router.post("/runtimes/{runtime_id}/recover-orphans")
@audited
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
    # 活跃窗口单点收敛到 task_activity 具名常量（数值沿用 1200s 不变，
    # 原 RECOVER_ACTIVITY_WINDOW 环境变量口除名——「一处定义」硬约束）；
    # 判定改走 has_recent_activity（Python 侧解析 epoch 比较），消除 TEXT 列逐字节
    # 比较对 created_at 写入格式的隐含依赖（表默认值空格格式行 / 无微秒 ISO 行）。
    from src.domains.runtime.engine.task_activity import (RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS,
                                       has_recent_activity)
    RECOVER_ACTIVITY_WINDOW = RECOVER_ORPHANS_ACTIVITY_WINDOW_SECONDS
    RECOVER_MAX_ATTEMPTS = int(os.environ.get("RECOVER_MAX_ATTEMPTS", "3"))
    RECOVER_GRACE_SECONDS = int(os.environ.get("RECOVER_GRACE_SECONDS", "300"))
    _now = datetime.now(timezone.utc)
    _active_cutoff = (_now - timedelta(seconds=RECOVER_ACTIVITY_WINDOW)).isoformat()
    _grace_cutoff_dt = _now - timedelta(seconds=RECOVER_GRACE_SECONDS)
    # P1-A：worker 自报活跃白名单（请求体可选，缺省空集合）。
    # 白名单是「调用方主动声明」的正向信号，优先级最高——命中即跳过往返，
    # 静默型长任务（长时间无 task_messages）不再被误判孤儿。
    # [P1-2 2026-12-19] 白名单只接受该 runtime 名下的任务（见下方过滤）；入口同时
    # 校验 runtime 归属，防止他人的 engine 触发本 runtime 的恢复流程。
    _active_whitelist_raw = set((body.active_task_ids if body else []) or [])
    # 「认领了但从未启动引擎会话」判死阈值（事件 ）：worker 把任务 claim 成 running，
    # 却始终没有写 runtime_session_id（引擎进程压根没起来），此时回炉 queued 只会被同一个
    # worker 再 claim 一次再卡一遍 —— 用户看到的就是永久 running 且 agent 没有任何输出。
    # 用比 300s 宽限期更短的阈值单独判死，让故障更早暴露（引擎冷启动上界 90s 足够）。
    from src.domains.runtime.agents.failure_info import (
        ENGINE_START_FAILURE_ERROR_TYPE, claim_no_session_fail_seconds,
        engine_never_started, engine_start_failure_text)
    CLAIM_NO_SESSION_FAIL_SECONDS = claim_no_session_fail_seconds()
    # 近期仍在上报消息的任务视为活跃，不参与孤儿回收（窗口需大于回收判定的静默容忍度）
    RECENT_MESSAGE_ACTIVE_SECONDS = int(os.environ.get("RUNTIME_RECENT_MESSAGE_ACTIVE_SECONDS", "180"))
    recovered, skipped_active, force_failed, skipped_young = [], [], [], []
    _fail_reason_by_tid: dict[str, str] = {}
    _fail_error_type_by_tid: dict[str, str] = {}
    skipped_active_reason = {}
    _require_runtime_owned(runtime_id, credential_id)
    with db_lock:
        c = db.cursor()
        _active_whitelist = _owned_active_task_ids(c, runtime_id, _active_whitelist_raw)
        # 一并取出「最近一次上报消息的时刻」：引擎说得出话就说明它还活着。
        # 缺这一条时，长任务在两步之间静默超过回收窗口就被判孤儿、回炉重认领，
        # 再卡再回炉，循环里每轮都去抢同一行 events（实测 1205 lock wait timeout），
        # 事件因此永远停在 running，前端表现为「处理中」但没有任何产出。
        from src.domains.runtime.engine.recovery_budget import (
            has_recovery_budget, recovery_select_expr, table_columns)
        _orphan_cols = table_columns(c)
        _has_recovery = has_recovery_budget(_orphan_cols)
        _recovery_expr = recovery_select_expr(_orphan_cols, "t")
        c.execute(
            "SELECT t.id, t.attempts, t.runtime_id, t.event_seq, t.started_at, t.created_at, "
            "COALESCE(t.runtime_session_id,''), "
            "(SELECT MAX(m.created_at) FROM task_messages m WHERE m.task_id=t.id), "
            "COALESCE(t.pool_tag,''), COALESCE(t.pool_agent_type,''), "
            f"COALESCE(t.agent_type,''), {_recovery_expr} "
            "FROM agent_tasks t WHERE t.runtime_id=? AND t.status IN ('dispatched','running')",
            (runtime_id,))
        rows = c.fetchall()
        _seq_by_tid = {}
        for tid, attempts, rid, ev_seq, _sa, _ca, _rs, _lm, _pt, _pat, _at, _rec in rows:
            _seq_by_tid[tid] = ev_seq
        for (tid, attempts, rid, _ev_seq, started_at, created_at, _rsid, _last_msg,
             _pool_tag, _pool_type, _agent_type, _recovery) in rows:
            # P1-A：白名单命中 → worker 自报仍在跑，直接 skipped_active。
            # 位置在年龄闸门与活跃窗口之前（白名单优先级最高）：静默型长任务即使
            # 超龄且窗口内无消息，也绝不会被回炉。
            if tid in _active_whitelist:
                skipped_active.append(tid)
                skipped_active_reason[tid] = "active_whitelist"
                continue
            # 近期仍在上报消息 = 引擎确实在跑，不能当孤儿回炉。
            # （回收 → 重认领 → 再回收的循环会让事件永远 running，见上方查询注释。）
            _lm_ts = parse_dt(_last_msg) if _last_msg else None
            if _lm_ts is not None and (_now.timestamp() - _lm_ts) <= RECENT_MESSAGE_ACTIVE_SECONDS:
                skipped_active.append(tid)
                skipped_active_reason[tid] = "recent_message"
                continue
            # 年龄基准（started_at，NULL 兜底 created_at）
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
            # 「认领但从未启动会话」→ 直接判死，不进无限回炉（事件 实锤：
            # worker 认领后引擎进程没起来，runtime_session_id 恒空、task_messages 恒 0，
            # 回炉后同一 worker 再次认领再次卡住，用户侧表现为永久 running 且无任何输出）。
            # 超阈值首轮即判死——回队只会被同一引擎再认领再次卡住，
            # 最终耗尽尝试；与 sweeper 的 sweep_no_session 同阈值、同文案、同归因。
            if engine_never_started(_rsid, _last_msg) and _age_seconds is not None \
                    and _age_seconds >= CLAIM_NO_SESSION_FAIL_SECONDS:
                _fail_txt = engine_start_failure_text(
                    _age_seconds, CLAIM_NO_SESSION_FAIL_SECONDS)
                # 代次守卫（started_at 快照）：sweeper 走独立连接并发处理同一行时，
                # 本事务 SELECT 之后可能该行已被 sweeper 判死（status 变更）或被新 worker
                # 重新 claim（started_at 变更）。rowcount=0 即放弃，避免重复判死与重复
                # 归还 busy_slot（重复递减会让并发槽跌破真实占用）。
                _upd = c.execute(
                    "UPDATE agent_tasks SET status='failed', attempts=?, "
                    "result_text=?, completed_at=? WHERE id=? "
                    "AND status IN ('dispatched','running') AND COALESCE(started_at,'')=?",
                    ((attempts or 0) + 1, _fail_txt, _now.isoformat(), tid,
                     started_at or ""))
                if not (getattr(_upd, "rowcount", 0) or 0):
                    continue
                if rid and rid > 0:
                    from src.domains.runtime.engine.service import release_busy_slot
                    release_busy_slot(rid, cursor=c)
                force_failed.append(tid)
                _fail_reason_by_tid[tid] = _fail_txt
                _fail_error_type_by_tid[tid] = ENGINE_START_FAILURE_ERROR_TYPE
                continue
            # 年龄闸门（）：started_at（NULL 兜底 created_at）距 now 不足
            # 宽限期 → 直接 skipped，防止刚派发的新任务被误判孤儿反复回炉。
            # 时间戳解析失败保守跳过闸门，继续后续活跃度检查（保持旧行为：回收）。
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
            # attempts 封顶：循环回炉保护
            # 整个事务回滚、端点 500、封顶安全网失效。改用 service.py 同款纯 SQL CASE
            # pool_agent_type 回填（对齐 master 侧回收；引擎删重建后防死定向）。
                pass
            _att = (attempts or 0) + 1
            # 归零回填参数：先读 agent_type（回炉转广播后同 tag 引擎可再领）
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
            # 槽位释放（与 service.py 回收/update_task_status/requeue_task 同款防负数写法）：
            # 旧代码两分支都不减 busy_slots → 每次回炉净漏 1 槽、force-fail 永久泄漏；
            # claim_by_tag 满载即拒领（busy>=max → None），漏 4 槽后引擎哑死。
            if rid and rid > 0:
                from src.domains.runtime.engine.service import release_busy_slot
                release_busy_slot(rid, cursor=c)
        db.commit()
    # （T2）：引擎重启续跑强制重铸会话 token。被回炉（recovered）的任务
    # 会由重启后的 worker 重新 claim 执行，旧进程手里的 tk_ 可能已过期/被撤销——
    # 不沿用旧值，强制走 sync_task_session_token(force=True) 轮换并回写 env_extra，
    # 与 cascade_resume.revive_and_reissue 同一 token 重签发原语。
    for _tid in recovered:
        try:
            from src.domains.runtime.engine.service import sync_task_session_token
            _new_tk = sync_task_session_token(_tid, force=True)
            if not _new_tk:
                log.warning(f"recover-orphans: token reissue returned empty for task {_tid}")
        except Exception as _tke:  # noqa: BLE001 - 换发失败不阻断判死/回炉主流程
            log.warning(f"recover-orphans: token reissue failed for task {_tid}: {_tke}")
    # attempts 封顶判死 → 完整回写关联事件诊断字段
    # （result/exit_code/completed_at，对齐 event_pipeline._fail_event 语义；
    # update_event_complete 终态保护天然幂等，双主 scp 同步两侧重复回写安全）
    for tid in force_failed:
        _seq = _seq_by_tid.get(tid)
        if not _seq:
            continue
        try:
            from src.domains.runtime.event_store import update_event_complete
            from src.domains.runtime.agents.failure_info import build_failure_info
            _reason = _fail_reason_by_tid.get(tid) or (
                "recover-orphans attempts cap reached (possible self-restart loop)")
            update_event_complete(
                _seq, "failed", exit_code=1,
                completed_at=datetime.now(timezone.utc).isoformat(),
                result=f"{_reason}, 任务判死",
                failure_info=build_failure_info(
                    error_type=_fail_error_type_by_tid.get(tid, "AttemptsExhausted"),
                    phase="recover",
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


# ===== 用户态端点（M2，保留）=====

@router.get("/tasks/{task_id}/status", operation_id="runtime_task_status", summary="Task status polling", description="Task status polling (chat front-end D5 typewriter fallback). Issue #539: also the authorized query path referenced by pipeline segment output.task_ref.query_path — returns full result_text for authorized callers; pipeline summaries only carry a redacted result_ref summary.")
def get_task_status(task_id: str, user: dict = Depends(require_no_session_token)):
    """任务状态轮询（chat 前端用，D5 打字机降级）。

    [Issue #6698] 与 /tasks/{task_id}/detail 同口径归属校验：先判可见性再读
    result_text，越权与任务不存在同形 404，不再向非归属调用方回他人执行结果。
    """
    ensure_task_user_access(task_id, user)
    task = service.get_task_status_view(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    return task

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


def _takeover_context_not_found(issue_number: str) -> HTTPException:
    """空态与越权共用同一 404：结构或文案一旦分叉，调用方即可据此判断他人任务是否存在。"""
    return HTTPException(
        status_code=404,
        detail={"code": 404, "message": f"没有找到 Issue #{issue_number} 正在运行的任务"},
    )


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
    issue_number = issue_number.lstrip("#")
    _issue_id = f"#{issue_number}"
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
        raise _takeover_context_not_found(issue_number)
    task_id, status, agent_type, skill, prompt, env_extra, cwd, runtime_id, task_repo_key, task_issue_id = row
    try:
        ensure_task_user_access(task_id, user)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise _takeover_context_not_found(issue_number) from None
        raise
    messages = service.list_task_messages_recent(task_id, limit=200)
    # （QA 审查 Optional）：env_extra 不再原样返回——信封行返回的是密文
    # （接管重建实际已失效），明文行则把凭据直接给到 API。改走 decrypt_env_extra：
    # 两种形态都还原为明文 JSON 串（类型不变，契约无感），顺带对存量明文行就地自愈。
    # 解密后的明文不得直接出网——按键名脱敏后再序列化（敏感键占位符），
    # 拒绝服务端正则覆盖不到的键（GRAPEKEY/GRAFANAKEY 等）明文泄露。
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
        # 归属校验已对任务不存在抛 404；此处仅覆盖校验后瞬态删除的竞态，同形收口。
        raise HTTPException(status_code=404, detail="not found")
    from src.domains.runtime.engine.env_extra_security import redact_env_extra
    _raw_env = task.get("env_extra") or {}
    _env_extra = redact_env_extra(_raw_env)
    # 派发期声明注入审计（仅变量名/状态，无值）随快照返回，
    # 任务卡片据此展示「缺失变量」，而不是等任务执行途中报错。
    from src.domains.runtime.pipeline.dispatch_env_declaration import (
        parse_dispatch_env_audit,
    )
    _dispatch_audit = parse_dispatch_env_audit(_raw_env)
    from src.kernel.pr_scope import pr_number_from_env_extra
    _pr_cwd = pr_number_from_env_extra(task.get("env_extra"))
    _cwd = _cwd_or_derived(task.get("cwd") or "", task.get("repo_key") or "",
                           task.get("agent_type") or "", task.get("issue_id") or "", task_id,
                           _pr_cwd)
    from src.kernel.issue_ident import event_seq_domain_fields
    return {
        "id": task["id"],
        "status": task["status"],
        "agent_type": task.get("agent_type") or "",
        "skill": task.get("skill") or "",
        "prompt": task.get("prompt") or "",
        "env_extra": _env_extra,
        "env_extra_error": task.get("env_extra_error") or "",
        "dispatch_env_missing": _dispatch_audit.get("missing") or [],
        "cwd": _cwd,
        "repo_key": task.get("repo_key") or "",
        "issue_id": task.get("issue_id") or "",
        "runtime_id": task.get("runtime_id") or 0,
        "event_seq": task.get("event_seq") or 0,
        **event_seq_domain_fields(task.get("event_seq")),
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
@audited
def cancel_task(task_id: str, user: dict = Depends(require_no_session_token)):
    """取消任务（M2-5）：置 cancelled；执行侧由 worker 感知退出。

    兼容期口径：保持已发布 2.3.0 语义（仅校验任务行存在），跨账号取消仍按
    既有行为返回 200；任务行不存在才返回 404。安全归属校验另行跟踪，不在
    本次兼容修复中静默改变已有调用方语义。
    """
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
@audited
def converge_event(task_id: str, user: dict = Depends(require_no_session_token)):
    """Issue #587：回报丢失补偿重试入口——按任务终态强制收敛关联事件（幂等）。

    兼容期口径：保持已发布 2.3.0 语义（仅校验任务行存在），跨账号收敛仍按
    既有行为返回 200；任务行不存在才返回 404。安全归属校验另行跟踪。
    """
    task = service.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "任务不存在"})
    _res = service.converge_event_to_task(task_id)
    log.info(f"converge-event: task={task_id} by={user.get('username', '')} result={_res.get('status')}")
    # 审查修复：补偿收敛同为管理端修复操作，与 terminate/redispatch 一致强制审计留痕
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


def _runtime_scope_visible(runtime_row, vis: dict) -> bool:
    """Whether the caller owns the requested device, making every task on it readable.

    Delegates to `task_access.engine_visible` so the whole-device view check and
    the per-task engine anchor stay on one predicate.
    """
    if not runtime_row:
        return bool(vis.get("admin"))
    return engine_visible(runtime_row[0], runtime_row[1], vis)


@router.get("/runtimes/{runtime_id}/tasks", operation_id="runtime_tasks_list", summary="List runtime tasks", description="Tasks of a device (front-end device view). Issue #6770: a worker session (tk_) may read the whole-device view of the runtime its own task runs on; other devices stay denied. Issue #6831: the response carries `total`/`has_more` alongside `limit`/`offset`, so callers can page the full task set instead of guessing from a silently truncated view; `total` counts the matching rows before the per-row visibility filter and `filtered_out` reports how many rows the current page dropped, so page the raw set by advancing `offset` by `limit` (not by `len(tasks)`).")
def list_runtime_tasks(runtime_id: int, user: dict = Depends(require_runtime_read),
                             status: str = "",
                             limit: int = Query(50, ge=1, le=500, description="最多返回条数，1-500"),
                             offset: Annotated[int, Query(ge=0, description="原始行集合的偏移（Issue #6831）；按 limit 步进，不要按本页 visible 行数步进，否则 filtered_out>0 时会漏行")] = 0,
                             repo: str = ""):
    """设备任务列表（M4 前端设备 [查看任务]）。

    Issue #4846：runtime_id=0 的终态任务按事件侧引擎归属兜底计入——
    no-progress 重派后未被认领、sweeper 收口 failed 的任务不再从设备视图消失。
    Issue #6770：worker 会话只读其自身任务所在 runtimes 的整机视图
    （`ensure_session_runtime_read` 先拦截跨 runtime），用户身份仍走账户级过滤。
    Issue #6831：`total` 与列表共用同一 WHERE，在 LIMIT 之前 COUNT；分页游标
    `offset` 作用于**原始行集合**。行级可见性仍在 Python 侧过滤（task_visible），
    因此 `total` = 过滤前行数、`filtered_out` = 本页被过滤掉的行数：
    - 整机视图（scope_visible）与 worker 会话不丢行，`总并集 + filtered_out == total`；
    - 受限调用方按 `offset += limit` 逐页取，下一页从原始集合继续，不会因本页过滤
      而漏行（不能用 `len(tasks)` 步进）。
    `has_more = offset + len(本页原始行) < total`，截断显式化。
    """
    worker_device_view = ensure_session_runtime_read(user, runtime_id)
    clauses: list = []
    params: list = []
    vis = load_user_visibility(user)
    with _domain_cursor("runtime") as c:
        c.execute("SELECT credential_id, host_name FROM agent_runtimes WHERE id=?",
                  (runtime_id,))
        scope_visible = _runtime_scope_visible(c.fetchone(), vis)
        fallback_ids = _terminal_task_ids_by_event_engine(c, [runtime_id], status)
        if fallback_ids:
            clauses.append(f"(t.runtime_id=? OR t.id IN ({','.join('?' * len(fallback_ids))}))")
            params.extend([runtime_id] + sorted(fallback_ids))
        else:
            clauses.append("t.runtime_id=?")
            params.append(runtime_id)
        if status:
            clauses.append("t.status=?")
            params.append(status)
        if repo:
            _base = repo.split(":", 1)[1] if ":" in repo else repo
            repo_key = f"gitcode:{_base}"
            _rk_list = [f"gitcode:{_base}", f"github:{_base}"]
            clauses.append(f"t.repo_key IN ({','.join('?' * len(_rk_list))})")
            params.extend(_rk_list)
        _where_sql = " AND ".join(clauses)
        c.execute(
            "SELECT COUNT(*) FROM agent_tasks t "
            "LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            f"WHERE {_where_sql}",
            params)
        _cnt = c.fetchone()
        total = int(_cnt[0] or 0) if _cnt else 0
        c.execute(
            "SELECT t.id, t.repo_key, t.agent_type, t.skill, t.status, t.exit_code, "
            "t.result_text, t.created_at, t.started_at, t.completed_at, t.issue_id, "
            "t.event_seq, t.user_id, t.account, r.credential_id, r.host_name, r.id "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            f"WHERE {_where_sql} ORDER BY t.created_at DESC LIMIT ? OFFSET ?",
            params + [limit, offset])
        _rows = c.fetchall()
        from src.kernel.issue_ident import event_seq_domain_fields
        tasks = []
        filtered_out = 0
        for r in _rows:
            if (not worker_device_view and not scope_visible
                    and not task_visible({
                        "user_id": r[12], "account": r[13], "repo_key": r[1],
                        "has_runtime": r[16] is not None,
                        "runtime_credential_id": r[14], "host_name": r[15],
                    }, vis)):
                filtered_out += 1
                continue
            tasks.append(
                {"id": r[0], "repo_key": r[1], "agent_type": r[2], "skill": r[3],
                 "status": r[4], "exit_code": r[5], "result_text": (r[6] or "")[:200],
                 "created_at": normalize_event_time(r[7]), "started_at": normalize_event_time(r[8]),
                 "completed_at": normalize_event_time(r[9]),
                 "issue_id": r[10] or "", "event_seq": r[11] or 0,
                 **event_seq_domain_fields(r[11])})
        return {"tasks": tasks, "total": total, "has_more": offset + len(_rows) < total,
                "limit": limit, "offset": offset, "filtered_out": filtered_out}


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
        # 本机直连引擎按设备视图同口径挂载计入
        with _domain_cursor("runtime") as c:
            c.execute("SELECT id, host_name FROM agent_runtimes WHERE credential_id=0")
            local_rows = c.fetchall()
        rids.extend(rid for rid, hn in local_rows
                    if engine_mounts_to_credential(0, hn, dev_name))
    if not rids:
        return {"tasks": []}
    ph = ",".join("?" for _ in rids)
    vis = load_user_visibility(user)
    scope_visible = bool(vis.get("admin")) or cid in vis["credential_ids"]
    with _domain_cursor("runtime") as c:
        # runtime_id=0 的终态任务按事件侧引擎归属兜底计入
        # （与设备视图同一归属函数，单一来源），--status 过滤口径一致。
        fallback_ids = _terminal_task_ids_by_event_engine(c, rids, status)
        if fallback_ids:
            clauses = [f"(t.runtime_id IN ({ph}) OR t.id IN ({','.join('?' * len(fallback_ids))}))"]
            params = list(rids) + sorted(fallback_ids)
        else:
            clauses = [f"t.runtime_id IN ({ph})"]
            params = list(rids)
        if status:
            clauses.append("t.status=?")
            params.append(status)
        params.append(limit)
        c.execute(
            "SELECT t.id, t.repo_key, t.agent_type, t.skill, t.status, t.exit_code, "
            "t.result_text, t.created_at, t.started_at, t.completed_at, "
            "t.user_id, t.account, r.credential_id, r.host_name, r.id "
            "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id = t.runtime_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC LIMIT ?",
            params)
        tasks = []
        for r in c.fetchall():
            if not scope_visible and not task_visible({
                "user_id": r[10], "account": r[11], "repo_key": r[1],
                "has_runtime": r[14] is not None,
                "runtime_credential_id": r[12], "host_name": r[13],
            }, vis):
                continue
            tasks.append(
                {"id": r[0], "repo_key": r[1], "agent_type": r[2], "skill": r[3],
                 "status": r[4], "exit_code": r[5], "result_text": (r[6] or "")[:200],
                 "created_at": normalize_event_time(r[7]), "started_at": normalize_event_time(r[8]),
                 "completed_at": normalize_event_time(r[9])})
        return {"tasks": tasks}


@router.get("/credentials/{cid}/worker-instances", operation_id="runtime_credential_worker_instances", summary="Active worker instances by credential", description="Worker instances currently holding a lease under one credential (Issue #6759). Operators and dispatch read which hosts/workdirs/pids share the credential, so a same-credential identity conflict is visible without scanning Worker or server logs.")
def list_credential_worker_instances(cid: int, user: dict = Depends(require_no_session_token)):
    """同一凭据当前的活跃 Worker 实例（Issue #6759 REQ-C2 平台侧查询面）。

    注册/心跳写入实例台账（worker_instances），此端点按凭据读出仍持租约的实例，
    让运维与派发侧判断「谁在共用该凭据」，不必翻 Worker/服务端日志。凭据 uid 是
    实例台账的稳定引用；从未注册过（无 uid）的凭据返回空列表。
    """
    vis = load_user_visibility(user)
    if not (bool(vis.get("admin")) or cid in vis["credential_ids"]):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "credential not visible to caller"})
    from src.domains.runtime.engine import worker_instances as _winst
    with _domain_cursor("runtime") as c:
        c.execute("SELECT credential_uid, name FROM runtime_credentials WHERE id=?", (cid,))
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404,
                                detail={"code": 404, "message": "credential not found"})
        cred_uid = (row[0] or "").strip()
        cred_name = row[1] or ""
        instances = _winst.active_instances(c, cred_uid) if cred_uid else []
    return {
        "credential_id": cid,
        "credential_uid": cred_uid,
        "credential_name": cred_name,
        "count": len(instances),
        "active_instances": instances,
    }


def _server_url() -> str:
    try:
        # E1（QA 建议）：register 响应的 server_url 是 worker 回连地址
        # （设备/CLI 回连服务端用），与 devstage RUNTIME_SERVER_URL / 任务 server_url
        # 同语义——对齐 get_worker_connect_url（未配置回退 server_base_url）。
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
    # 默认 --server 注入本机回连地址：用户漏写 --server 时脚本原来会退回占位域名
    # grape.example.com，worker 永远连不上、状态一直离线（flaskb_11061758 事故）。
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


def _package_sha256(path: str) -> str:
    """包文件 sha256（下载接口日志用；30MB 级，流式读）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _log_worker_package(route: str, pkg: str, *, phase: str) -> None:
    """下载接口四段日志：start / package（大小+版本+校验）/ end。"""
    try:
        size = os.path.getsize(pkg)
    except OSError:
        size = -1
    if phase == "start":
        log.info("worker package download start route=%s", route)
        return
    if phase == "package":
        try:
            from src.kernel.worker_package import package_version

            ver = package_version()
        except Exception:  # noqa: BLE001 - 版本只用于日志，读失败不阻断下载
            ver = ""
        log.info("worker package download package route=%s file=%s bytes=%s version=%s sha256=%s",
                 route, os.path.basename(pkg), size, ver, _package_sha256(pkg))
        return
    log.info("worker package download end route=%s bytes=%s", route, size)


def _serve_cached_worker_package(*, nginx_redirect: bool):
    """只读下发缓存中的 worker 安装包（Issue #6923），不在请求内构建。

    - 缓存包存在：直接下发（失配时优先发上一版可用包，标记 stale 并登记后台
      单飞重建——可用性优先，重建在后台收敛）；
    - 无任何可用包（冷启动）：登记后台单飞构建后返回 503 + Retry-After，
      错误体按后台构建状态区分「构建中/上次构建失败」。
    """
    from fastapi.responses import FileResponse, Response
    from src.kernel import worker_package as wp
    pkg = wp.PKG_PATH
    if not os.path.isfile(pkg):
        # 先取状态再登记：刚失败的构建在错误体里可区分「构建失败」（登记后仍会重启一次构建）
        st = wp.background_build_status()
        wp.start_background_build()
        if st.get("state") == "failed":
            raise HTTPException(
                status_code=503,
                detail={"code": 503, "message": "worker package build failed, retry later",
                        "build_state": "failed", "build_error": st.get("error", "")},
                headers={"Retry-After": "30"},
            )
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "message": "worker package build in progress, retry later",
                    "build_state": "building"},
            headers={"Retry-After": "30"},
        )
    try:
        stale = wp.cache_stamp_stale()
    except Exception as _e:  # noqa: BLE001
        log.warning(f"worker_package: cache stamp check failed: {_e}")
        stale = False
    if stale:
        log.info(
            f"worker_package: serving stale cached package (stamp mismatch), "
            f"background rebuild scheduled: code={wp.worker_code_version()}")
        wp.start_background_build()
    if nginx_redirect and os.environ.get("GRAPE_WORKER_NGINX_REDIRECT", "").lower() in ("1", "true", "yes"):
        _nginx_path = pkg[1:] if pkg.startswith("/") else pkg
        return Response(
            headers={
                "Content-Type": "application/gzip",
                "Content-Disposition": 'attachment; filename="grape-worker.tar.gz"',
                "X-Accel-Redirect": f"/_internal/{_nginx_path}",
            },
            status_code=200,
        )
    return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")


@router.get("/grape-worker.tar.gz")
def runtime_worker_package_public(
    os_name: str | None = Query(None, alias="os", description="目标平台，如 windows；缺省=linux 双架构"),
    arch: str | None = Query(None, description="目标架构（可选，Linux 仍双架构捆绑）"),
):
    """公开下发 Worker 绿色安装包 tar.gz（无需鉴权）。

    包内仅含 worker 运行代码（无任何敏感信息，凭据由安装命令 --token 注入），
    供「凭据申请页一键安装命令」直接 curl 下载：
      curl -fsSL <server>/api/runtime/grape-worker.tar.gz -o grape-worker.tar.gz
    只读缓存产物（Issue #6923）：失配优先发上一版、无包 503+Retry-After，
    重建统一走后台单飞构建（见 src/kernel/worker_package.py）。
    Issue #4428：``?os=windows`` 取 Windows 变体（剥离 Linux 双架构 Python 运行时），
    请求内构建该变体；无参保持 Linux 双架构只读缓存原行为。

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
    _log_worker_package("public", "", phase="start")
    from src.kernel import worker_package as wp
    try:
        from src.kernel.worker_package import normalize_variant as _nv
        if _nv(os_name) != wp._VARIANT_DEFAULT:
            # Windows 变体（Issue #4428）：请求内构建并缓存（各变体独立缓存文件）
            from src.kernel.worker_package import build_package
            try:
                pkg = build_package(platform="windows")
            except Exception as e:
                raise HTTPException(status_code=500, detail={"code": 500, "message": f"build worker package failed: {e}"})
            if not pkg or not os.path.isfile(pkg):
                raise HTTPException(status_code=500, detail={"code": 500, "message": "worker package not found"})
        else:
            pkg = wp.PKG_PATH
            if not os.path.isfile(pkg):
                # 只读缓存产物（Issue #6923）：无包冷启动不在请求内构建，后台单飞后 503
                st = wp.background_build_status()
                wp.start_background_build()
                log.warning("worker package download no package route=public state=%s", st.get("state", ""))
                if st.get("state") == "failed":
                    raise HTTPException(
                        status_code=503,
                        detail={"code": 503, "message": "worker package build failed, retry later",
                                "build_state": "failed", "build_error": st.get("error", "")},
                        headers={"Retry-After": "30"},
                    )
                raise HTTPException(
                    status_code=503,
                    detail={"code": 503, "message": "worker package build in progress, retry later",
                            "build_state": "building"},
                    headers={"Retry-After": "30"},
                )
            try:
                stale = wp.cache_stamp_stale()
            except Exception as _e:  # noqa: BLE001
                log.warning("worker_package: cache stamp check failed: %s", _e)
                stale = False
            if stale:
                log.info(
                    "worker_package: serving stale cached package (stamp mismatch), "
                    "background rebuild scheduled: code=%s", wp.worker_code_version())
                wp.start_background_build()
            _log_worker_package("public", pkg, phase="package")
        # P2-D: nginx X-Accel-Redirect mode — let nginx serve the file directly
        if os.environ.get("GRAPE_WORKER_NGINX_REDIRECT", "").lower() in ("1", "true", "yes"):
            _nginx_path = pkg[1:] if pkg.startswith("/") else pkg
            _log_worker_package("public", pkg, phase="end")
            from fastapi.responses import Response
            return Response(
                headers={
                    "Content-Type": "application/gzip",
                    "Content-Disposition": f'attachment; filename="grape-worker.tar.gz"',
                    "X-Accel-Redirect": f"/_internal/{_nginx_path}",
                },
                status_code=200,
            )
        _log_worker_package("public", pkg, phase="end")
        from fastapi.responses import FileResponse
        return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")
    finally:
        with _pkg_download_lock:
            _pkg_download_count -= 1


@router.get("/install/package")
def runtime_install_package(
    credential_id: int = Depends(_require_credential),
    os_name: str | None = Query(None, alias="os", description="目标平台，如 windows；缺省=linux 双架构"),
    arch: str | None = Query(None, description="目标架构（可选，Linux 仍双架构捆绑）"),
):
    """下发 Worker 安装包 tar.gz（rta_ 鉴权，只读缓存产物，Issue #6923）。

    见 worker-server-delivery-design.md §2.1。用法（安装脚本内部调用）：
      curl -fsSL -H "Authorization: Bearer ***" <server>/api/runtime/install/package
    失配优先发上一版可用包 + 后台单飞重建；无包 503 + Retry-After（错误体可区分
    构建中/构建失败）。
    Issue #4428：``?os=windows`` 取 Windows 变体（剥离 Linux 双架构 Python 运行时），
    请求内构建该变体；无参保持 Linux 只读缓存原行为。
    """
    from src.kernel.worker_package import normalize_variant as _nv
    if os_name and _nv(os_name) != "linux":
        from fastapi.responses import FileResponse
        from src.kernel.worker_package import build_package
        try:
            pkg = build_package(platform=_nv(os_name))
        except Exception as e:
            raise HTTPException(status_code=500, detail={"code": 500, "message": f"build worker package failed: {e}"})
        if not pkg or not os.path.isfile(pkg):
            raise HTTPException(status_code=500, detail={"code": 500, "message": "worker package not found"})
        return FileResponse(pkg, media_type="application/gzip", filename="grape-worker.tar.gz")
    return _serve_cached_worker_package(nginx_redirect=False)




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
    from src.domains.mgmt.public import get_server_base_url  # 跨域走 owner public
    from src.kernel.org_scope import normalize_org_id as _org_key  # kernel 叶子单源（F3，QA A8）
    from src.domains.runtime.engine.executor import discover_backends
    from src.kernel.repo_key import from_repo_key

    base = (get_server_base_url() or "").rstrip("/")
    local = discover_backends()
    remote = []
    _user_visible = []
    _user = user.get("username") or ""
    _uid = str(user.get("id") or "")
    _org_id = user.get("org_id", 0) or 0
    # F3：org 可见性比较统一 settings._org_key 字符串口径（哨兵族
    # ''/'0'/'None'/0/None 折叠 ''，uuid 组织原样），与写侧 runtime_register 同源。
    # 旧 SQL `ar.org_id=0` 在 SQLite 是 TEXT 比较（'' ≠ 0）、MySQL 却把 '' 转 0，
    # 经 runtime_register 落库 '' 的在线引擎在 SQLite 侧恒被过滤 → needs_worker 误报。
    _org_self_key = _org_key(_org_id)
    # repo 匹配值：单一真源等值匹配（engine_onboarding_repo_key）——带前缀原样、
    # 裸形态查 managed_repos 定唯一前缀。不做多形态撒网 IN（跨平台同名仓库泄漏）。
    _rk = engine_onboarding_repo_key(repo or "")
    # agent_runtimes / runtime_credentials 属 runtime 域，此前用进程主库
    # （持进程锁的 session_manager 连接）读取——三库拓扑下 mgmt 进程主库没有这两张表，必 1146；
    # 异常被下面 except 吞成 WARNING，remote 恒空、needs_worker 恒 true（4 台主控约
    # 216 条/小时）。改走内核唯一路由 `cursor_for("runtime")`：domain → 域连接；
    # local → 进程主库（单库拓扑/本域进程零回归）；三库缺 DSN → DomainUnavailable
    # （绝不静默回落 mgmt）。只读查询，无需事务提交。
    degraded = False
    degraded_reason = ""
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            # 判定语义：本端点回答"该用户是否还有可用的执行引擎"——
            # global（本组织内免提示）+ 本人 user-scope + 本人名下所有 repo-scope
            # （不限当前 repo）。repo_key 用于 remote_engines 的上下文过滤（展示）。
            #
            # 列名修复：此前误用 runtime_credentials 的列名（device_name/owner_name）
            # 查 agent_runtimes——SQLite 抛 no such column 被 except 吞掉，
            # remote 恒空、有在线 worker 的部署也被误报 needs_worker=true。

            # 归属三态（注册链路 runtime.py:160-202）：user-scope 行
            # owner_id=str(grape_accounts.id)；repo-scope 行 owner_id=仓库全名
            # （须 JOIN runtime_credentials.owner_name 才能按用户名覆盖）；
            # global 行 owner_id=''。org 隔离与 dashboard/settings 引擎列表同惯例。
            c.execute(
                "SELECT ar.id, ar.name, ar.status, "
                "COALESCE(NULLIF(ar.host_name,''), ar.display_name, ar.name) AS device_name, "
                "ar.scope, ar.repo_key, ar.org_id "
                "FROM agent_runtimes ar "
                "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
                "WHERE ar.status='online' "
                "AND (ar.scope='global' OR ar.owner_id=? OR LOWER(rc.owner_name)=LOWER(?)) "
                "ORDER BY ar.id",
                (_uid, _user),
            )
            _cols = [d[0] for d in (c.description or [])]
            _all = [{k: row[i] for i, k in enumerate(_cols)} for row in (c.fetchall() or [])]
            # F3：org 隔离判定移入 Python 侧 _org_key 过滤（不再让
            # SQLite TEXT '' / MySQL ''→0 的转换差异决定可见性）。语义不变：
            # 未归属哨兵族（''）与本人组织可见；他组织引擎不计数、不展示。
            # 个人/本机档跟人走：本查询已限定本人/本人凭据，组织维度不再挡住它们。
            _all = [e for e in _all
                    if e.get("scope") in ("user", "local")
                    or _org_key(e) in ("", _org_self_key)]
            # needs_worker 判定：用户视角全部（global + 本人一切 scope）
            _user_visible = _all
            if _rk:
                remote = [e for e in _all if e.get("scope") != "repo" or e.get("repo_key") == _rk]
            else:
                remote = [e for e in _all if e.get("scope") != "repo"]
    except Exception as e:
        degraded = True
        degraded_reason = "query_failed"
        # 路由定位字段（同 / 口径）：单行日志即可回答「本进程连的是哪个库」，
        # 避免「旧进程未重启」与「仍在打 mgmt 库」两种根因在日志上同形。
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
@audited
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

    # 本机直连：直接扫描
    if cred_id == 0:
        skill_details = _scan_engine_skills_detail(engine_name)
        _ls_json = json.dumps([s["name"] for s in skill_details], ensure_ascii=False)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_runtimes SET local_skills=?, skill_scan_result=?, pending_skill_scan=0 WHERE id=?",
                      (_ls_json, json.dumps(skill_details, ensure_ascii=False), runtime_id))
            db.commit()
        return {"skills": skill_details, "count": len(skill_details), "status": "done"}

    # 远端 worker：标记扫描指令，等待 worker 回报
    if pending:
        if scan_result:
            return {"skills": json.loads(scan_result), "count": len(json.loads(scan_result)),
                    "status": "done", "cached": True}
        return {"status": "pending", "skills": [], "count": 0}

    # pending=0：如果已有缓存结果且非 force，直接返回（轮询场景下 worker 已回报）
    if scan_result and not force:
        _cached = json.loads(scan_result)
        return {"skills": _cached, "count": len(_cached), "status": "done", "cached": True}

    # 首次扫描或 force 重新扫描：标记 pending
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
@audited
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
    # QA 架构守护 A1（Critical）：开放接口必须校验角色值域。此前值域外标签会通过
    # 「非空」守卫，先删光真实角色行、再插入 bogus 并置 tags_user_set=1 —— 引擎从此
    # 对任何任务都不可选。值域外一律 400，且不写任何行、不改 flags。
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
        # 先写 engine_capabilities：先删旧标签，再插新标签。
        # 复审（2026-11-20）：只删「平铺角色行」，保留冒号派生行
        # （engine:/scene:/scope: 由 sync_derived_agent_tags 维护）。此前无条件 DELETE
        # 会把派生行一并清掉，需等下一次心跳重派生，窗口内按场景/作用域筛引擎会漏这台。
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
        # 标记用户已手动设过标签，心跳注册不再自动补 'all'
        c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (runtime_id,))
        # 再回写 agent_tags（派生缓存，保持与 engine_capabilities 一致）
        sync_agent_tags(runtime_id)
        if not _dbreg.uses_own_dsn("runtime"):
            db.commit()
    log.info(f"Runtime tags set: rid={runtime_id} tags={tags} (engine_capabilities → agent_tags synced)")
    # F2（C3）：标签写入审计，经 mgmt public 写（runtime 域不直连 audit_logs）。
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
@audited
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
    # F2（C3）同口径审计：经 mgmt public 写（runtime 域不直连 audit_logs）。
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
@audited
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
        # Required-2：人工设置即「来源=manual」——容量闸的 provider 派生
        # （apply_cloud_max_concurrent / reconcile）此后不得再自动改写该值，否则用户
        # 手工配的并发上限会被 provider max_sandboxes 覆盖掉且无从区分。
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
@audited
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
        # 场景标签变更必须同步派生标签（scene: 冒号行 + agent_tags 快照），
        # 否则 selector 的 scene: 维度仍读到旧的 engine_capabilities 行，出现「改了场景却 0 命中」。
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
            # [云引擎标签修复] engine: 维度按 engine_type 派生（云四段名不入标签）
            sync_derived_agent_tags(c, runtime_id, row[0], _cred_scope, deduped, row[3] or "",
                                    engine_type=_et_c)
        db.commit()
    log.info(f"Runtime scene_tags set: rid={runtime_id} scene_tags={deduped} (derived tags synced)")
    return {"scene_tags": deduped}



class AliasBody(BaseModel):
    alias: str = ""


@router.put("/runtimes/{runtime_id}/alias", operation_id="runtime_alias_set", summary="Set runtime alias", description="Sets an engine alias; an empty string clears it.")
@audited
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



# ===== MR-2b（2026-11-05）：worker trace 中继（LGTM 不对 worker 开放，经主控 C 进程转发）=====
# 设计：docs/weekly-10/worker-trace-relay-layer2-design.md
# - worker 的 OTLP/HTTP exporter 指向 {RUNTIME_SERVER_URL}/api/runtime/traces（既有通道+Bearer）
# - 本端点透传 body（protobuf/json/gzip 原样，零解析）→ OTLP_RELAY_TARGET/v1/traces
# - 鉴权复用 _require_credential（与 claim 同款）；失败透传状态码，业务零影响
# 目标值按请求现读环境变量（不要恢复成模块级常量）：
# ① 模块导入时快照 env，运维改了 OTLP_RELAY_TARGET 却没重启进程，端点会一直回
# 503「trace relay disabled」，nginx 日志里只有一行 503，分不清「没配」和
# 「配了没重启」。

# ② 换一种不带该 env 的启动方式（自定义 EnvironmentFile / 手工起进程）同样会
# 静默回 503。现读后 env 变更立即生效；真没配时降级 503 并留一条限频告警。
def _relay_target() -> str:
    return (os.environ.get("OTLP_RELAY_TARGET") or "").strip()


_relay_warn_ts = 0.0
# 启动自检只跑一次（进程内）；与请求期提示共用 _warn_relay_disabled
# 的 10 分钟窗口，避免启动就 WARN 一次、首个请求又 WARN 一次。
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


# 禁用态是**配置态确定性分支**（不是事故）——给响应加确定性标记头，
# 让访问日志分级能精确区分「中继自己拒绝的 503」与「上游 LGTM 故障透传的 5xx」。
# 告警频次由 _warn_relay_disabled 的 10 分钟窗口统一节制（13 台 worker × 每 5s 一批，
# 逐条告警会刷屏）。
RELAY_DISABLED_HEADER = "X-Grape-Trace-Relay"

from fastapi.responses import Response as _RelayResponse

# 同名 Counter 在本文件历史上被定义过两次（第二处重复注册抛 ValueError，except 把
# _relay_total 置 None），结果是中继一直在转发、指标却只有 HELP/TYPE 没有任何样本。
# 只保留本处定义；创建失败要留痕，不能再静默降级。
#
# （合入评审分支后重新收敛）：本模块会在同一进程内被重新导入
# （tests/conftest.py 的 sys.modules 逐用例隔离、进程内 reload），而 insight registry 由
# 会话级夹具提前载入并跨用例存活——第二次构造同名 collector 抛 DuplicateTimeseries，
# `_relay_total` 又被 except 吞成 None，中继打点整体静默（的五条指标用例与本单
# 打点用例实测变红）。所以构造成功后把对象挂在 registry 上做锚点，重导入直接复用同一个

# collector：指标连续、sample 的 label 口径不变，且全仓仍只有这一处构造。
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
    # 锚点写失败只影响「重导入复用」，本次构造的 collector 仍然可用——退化为原行为，
    # 但必须留痕（与本处「不再静默吞掉锚点失败」的收敛口径一致，不用 contextlib.suppress）。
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
        # 配置缺失是确定性禁用（重试无意义）。body/状态码契约不变，
        # 只加标记头供访问日志精确降噪；补配置提示按 10 分钟限频（见 _warn_relay_disabled）。
        _warn_relay_disabled()
        # 禁用态也要计入 status="503"——否则「没配」永远进不了指标/告警。
        _relay_count("503")
        return _RelayResponse(status_code=503,
                              content='{"detail":"trace relay disabled"}',
                              media_type="application/json",
                              headers={RELAY_DISABLED_HEADER: "disabled"})
    # 公开端点（虽要求 runtime token）仍需限体：OTLP 批量包通常 <512KB。
    # 架构守护 Medium-1：先按 content-length 拒绝，避免超大包整块读入内存造成尖峰。
    _max_body = int(os.environ.get("GRAPE_TRACE_RELAY_MAX_BODY", str(2 * 1024 * 1024)))
    if int(request.headers.get("content-length") or 0) > _max_body:
        return _RelayResponse(status_code=413,
                              content='{"detail":"payload too large"}',
                              media_type="application/json")
    # 客户端（worker OTLP exporter 经网关）在 body 读完前断开时，Starlette
    # 抛 `ClientDisconnect`（`str()` 为空）。此前该异常落在 `try` 之外、一路冒到全局处理器，
    # 表现为该端点 500 且 `API error (...): ` detail 为空——客户端早已断开，却把「客户端
    # 主动中止」记成服务端故障（污染 5xx 口径，worker 出口按 5xx 重试放大）。
    # 现在显式收口：按 OTLP/HTTP 语义返回 204（已接收、无可回执，2xx 不触发 worker 重试），
    # INFO 记录 request_id 便于关联，并单独计数 status="client_disconnect"。
    # 只捕获 ClientDisconnect（不 catch Exception）：上游/内部故障仍走 502/500 原路径。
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
        _cred_max = _credential_max_concurrent(c, cred.id)
    if not row:
        raise HTTPException(status_code=401, detail={"code": 401, "message": "runtime credential revoked or not found"})
    name, cred_type, platform = row[0] or "", (row[1] or "worker").lower(), (row[2] or "").lower()
    # [锚简化 2026-11-04 用户裁定] server_instance 去除（复合锚 instance 段唯一存在理由=
    # credential_id 跨主控撞号，credential_uid 全局唯一后消解）；credential_uid 替位——
    # 安装脚本据此派生目录键 CRED_KEY（同机多 worker 单锚）。旧库缺列降级 ''（迁移前启动不塌）。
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
        "max_concurrent": _cred_max,
    }



class SandboxStatusBody(BaseModel):
    # worker 侧 issue_id / provider_id 可能是 int（任务行 / coerce_provider_id），
    # 而 Pydantic v2 不做 int→str 隐式转换，原 str 声明会让每次上报 422 且被静默吞掉。
    # 接收端放宽为 int|str 并统一归一为 str，落库口径不变；其它类型显式 422。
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
    # provider 显式生命周期事件（created/evicted/oom_killed/host_shutdown）；
    # 缺省时由 state 推导（running/creating → created，evicted/oom_killed/host_shutdown 同名）。
    event_type: str = ""
    event_seq: "int | str" = ""   # 可选：调用方已知事件序号时直接对齐，否则按 task 反查
    instance_id: str = ""         # 复用 grape_t_cloud_sandboxes.id；创建前绑定
    # desired/observed read model (2026-12-17): Worker 观测版本与墓碑
    worker_id: str = ""
    generation: int = 0
    observed_at: str = ""
    desired_state: str = ""
    tombstone: int = 0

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


def _get_task_row(task_id: str):
    """[P0-1 2026-12-19] 从 runtime 属主库读任务归属（列是 id，不是 task_id）。

    缺行 -> 404；读失败 -> 503。绝不吞异常返回 0/""，否则 user/repo scope
    会因空归属跳过校验（fail-open）。
    """
    _tid = str(task_id or "").strip()
    if not _tid:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "TASK_NOT_FOUND", "message": "task not found"})
    try:
        from src.kernel import db_registry as _dbreg
        with _dbreg.cursor_for("runtime") as c:
            c.execute("SELECT user_id, repo_key FROM agent_tasks WHERE id=?", (_tid,))
            row = c.fetchone()
    except HTTPException:
        raise
    except Exception as _e:  # noqa: BLE001 - 归属读失败必须 fail-closed，不能跳过校验
        log.warning(f"task owner lookup failed task={_tid}: {_e}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "TASK_LOOKUP_FAILED",
            "message": "task owner lookup failed"})
    if not row:
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "TASK_NOT_FOUND", "message": "task not found"})
    return row


def _get_task_user_id(task_id: str) -> str:
    # user_id 在库里是 TEXT（真实用户 id 可能是 UUID）；按字符串比较，避免 int()
    # 在合法任务上抛 ValueError。空值仍视为「无归属」，由 user scope fail-closed。
    row = _get_task_row(task_id)
    return str(row[0] or "")


def _get_task_repo_key(task_id: str) -> str:
    row = _get_task_row(task_id)
    return row[1] or ""


def _check_task_access(task_id: str, cred: CredentialContext) -> int:
    """[沙箱迁移] BOLA 校验。global 放行，repo/user 校验后放行。

    核心原则：worker 认领了任务（claim_by_tag 已做 scope 过滤），
    后续操作（start/complete/fail/progress）必须放行，否则任务卡死。
    """
    if cred.scope == 'global':
        return _get_task_user_id(task_id)

    if cred.scope == 'repo':
        _task_repo = _get_task_repo_key(task_id)
        if cred.repo_key:
            if not _task_repo:
                raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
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
        _cred_user_id = str(cred.owner_id or "")
        if not _task_user_id:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        if _cred_user_id and _cred_user_id != _task_user_id:
            raise HTTPException(status_code=403, detail={"code": 403, "message": "forbidden"})
        return _task_user_id

    return _get_task_user_id(task_id)


class SandboxObservedBody(BaseModel):
    provider_id: "int | str" = ""
    instance_id: str = ""
    sandbox_id: str = ""
    state: str = "running"
    generation: int = 0
    observed_at: str = ""
    task_id: str = ""
    # [P1 2026-12-19] observe 收养平台箱时的模板/引擎元数据：有值才落库，空值不覆盖、不伪造。
    template_id: str = ""
    template_name: str = ""
    engine_type: str = ""

    @field_validator("provider_id", mode="before")
    @classmethod
    def _norm_obs_pid(cls, v):
        return str(v if v is not None else "")


class SandboxObservedBatchBody(BaseModel):
    events: list[SandboxObservedBody] = []


def _validate_observed_task(task_id: str, provider_id: str, cred) -> str:
    """P1-1：observed 的 task 必须存在、可访问且与 provider 一致；probe: 不当 task。"""
    _task = str(task_id or "")
    if not _task:
        return ""
    if _task.startswith("probe:"):
        return ""
    _check_task_access(_task, cred)
    _ctx = _task_provider_context(_task)
    _tpid = str(_ctx.get("provider_id") or "")
    if _tpid and str(provider_id or "") != _tpid:
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
            "message": "observed task belongs to another provider"})
    return _task


def _apply_sandbox_observed(body: SandboxObservedBody, cred, worker_id: str) -> bool:
    from datetime import datetime, timezone
    from src.kernel.sandbox_states import LIVE_SANDBOX_STATES
    _pid = str(body.provider_id or "")
    _sid = str(body.sandbox_id or "").strip()
    if not _pid or not _sid:
        raise HTTPException(status_code=400, detail={"code": 400, "message": "provider_id/sandbox_id required"})
    _state = str(body.state or "running").strip()[:32]
    _gen = max(0, int(body.generation or 0))
    _now = datetime.now(timezone.utc).isoformat()
    _obs = str(body.observed_at or _now)[:64]
    _iid = str(getattr(body, "instance_id", "") or "")
    # [架构修正 2026-12-19] Probe 不是 Task：旧 Worker 仍可能把 ``probe:<job_id>``
    # 当作本地 task 身份随 observed 上报。服务端不得把它当任务写回台账。
    if _state not in _REPORTABLE_SANDBOX_STATES:
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "SANDBOX_STATE_INVALID",
            "message": f"state '{_state}' is not reportable"})
    _task = _validate_observed_task(getattr(body, "task_id", ""), _pid, cred)
    # [P1 2026-12-19] observe 收养平台箱时的模板/引擎元数据：有值才落库，空值不覆盖、不伪造。
    _tpl_id = str(getattr(body, "template_id", "") or "").strip()[:191]
    _tpl_name = str(getattr(body, "template_name", "") or "").strip()[:255]
    _eng_type = str(getattr(body, "engine_type", "") or "").strip()[:64]
    with db_lock:
        c = db.cursor()
        # P1-3：同 sandbox_id 已存在时 provider 必须一致（空 provider 的 legacy
        # 行允许本次观测补齐 provider；跨 provider 一律拒绝）。
        c.execute("SELECT provider_id, task_id FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
                  (_sid,))
        _rowp = c.fetchone()
        if _rowp is not None and str(_rowp[0] or "") not in ("", _pid):
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "sandbox row belongs to another provider"})
        _existing_task = str(_rowp[1] or "") if _rowp is not None else ""
        if _existing_task and _task and _existing_task != _task:
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_TASK_MISMATCH",
                "message": "sandbox row belongs to another task"})
        if _iid:
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET provider_id=?, sandbox_id=CASE WHEN ?!='' THEN ? ELSE sandbox_id END, "
                "state=?, observed_at=?, worker_id=?, generation=CASE WHEN ?>0 THEN ? ELSE generation+1 END, "
                "last_refresh_at=?, task_id=CASE WHEN ?!='' THEN ? ELSE task_id END, "
                "template_id=CASE WHEN ?!='' THEN ? ELSE template_id END, "
                "template_name=CASE WHEN ?!='' THEN ? ELSE template_name END, "
                "engine_type=CASE WHEN ?!='' THEN ? ELSE engine_type END "
                "WHERE id=? AND (provider_id=? OR provider_id='') "
                "AND (?=0 OR ?>generation OR (?=generation AND state=?)) "
                "AND (state NOT IN ('killed','lost') OR ? IN ('killed','lost'))",
                (_pid, _sid, _sid, _state, _obs, worker_id, _gen, _gen, _now,
                 _task, _task,
                 _tpl_id, _tpl_id, _tpl_name, _tpl_name, _eng_type, _eng_type, _iid,
                 _pid, _gen, _gen, _gen, _state, _state))
            if int(c.rowcount or 0) > 0:
                db.commit()
                return True
        c.execute(
            "UPDATE grape_t_cloud_sandboxes SET provider_id=?, state=?, observed_at=?, "
            "worker_id=?, generation=CASE WHEN ?>0 THEN ? ELSE generation+1 END, "
            "desired_state=CASE WHEN ? IN ('killed','lost') THEN ? ELSE desired_state END, "
            "last_refresh_at=?, task_id=CASE WHEN ?!='' THEN ? ELSE task_id END, "
            "template_id=CASE WHEN ?!='' THEN ? ELSE template_id END, "
            "template_name=CASE WHEN ?!='' THEN ? ELSE template_name END, "
            "engine_type=CASE WHEN ?!='' THEN ? ELSE engine_type END "
            "WHERE sandbox_id=? AND (provider_id=? OR provider_id='') "
            "AND (?=0 OR ?>generation OR (?=generation AND state=?)) "
            "AND (state NOT IN ('killed','lost') OR ? IN ('killed','lost'))",
            (_pid, _state, _obs, worker_id, _gen, _gen, _state, _state, _now,
             _task, _task,
             _tpl_id, _tpl_id, _tpl_name, _tpl_name, _eng_type, _eng_type, _sid,
             _pid, _gen, _gen, _gen, _state, _state))
        applied = int(c.rowcount or 0) > 0
        if not applied:
            from src.kernel.sandbox_uid import new_row_uid as _nru_obs
            # [P1 2026-12-19] 观测收养：既无 task 归属也无模板元数据的平台箱无法归属，
            # 不得作为正常 running 长期保留（否则列表出现“无 task/无模板”的幽灵 running 行）。
            _ins_state, _ins_error = _state, ""
            if _state in LIVE_SANDBOX_STATES and not _task and not _tpl_id:
                _ins_state = "lost"
                _ins_error = ("unattributed observed sandbox: no task_id and no template metadata; "
                              "recorded lost until ownership is established")[:500]
            c.execute(
                "INSERT OR IGNORE INTO grape_t_cloud_sandboxes "
                "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
                "last_refresh_at, agent_installed, task_id, created_by, template_id, template_name, "
                "engine_type, last_error, desired_state, observed_at, worker_id, generation) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_nru_obs(), "", "", _sid, "", _pid, _ins_state, _now, _now, 0,
                 _task, 0, _tpl_id, _tpl_name, _eng_type, _ins_error,
                 _ins_state, _obs, worker_id, _gen or 1))
            applied = int(c.rowcount or 0) > 0
        db.commit()
    return applied



@router.post("/sandbox-instances/observed")
def runtime_sandbox_observed(body: SandboxObservedBody,
                             cred: CredentialContext = Depends(_require_credential_ctx)):
    """Worker 上报单实例 observed；worker_id 由 token 推导，不信任请求体。"""
    from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
    _pid = str(body.provider_id or "")
    try:
        _allowed = sandbox_provider_ids_by_credential(int(cred.id)) or []
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"code": 503, "message": "provider auth unavailable"}) from exc
    if _pid not in _allowed:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "provider not bound to credential"})
    # P1-3：observed 的 task_id 也必须属于该 provider（伪造 task 归属 → 403）。
    _obs_task = str(getattr(body, "task_id", "") or "").strip()
    if _obs_task and not _obs_task.startswith("probe:"):
        _tctx = _task_provider_context(_obs_task)
        if not _tctx:
            log.warning(f"observed rejected reason=task_not_found "
                        f"credential={int(cred.id)} task={_obs_task} provider={_pid}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_TASK_NOT_FOUND",
                "message": "observed task does not exist"})
        _tpid = str(_tctx.get("provider_id") or "")
        if _tpid and _tpid != _pid:
            log.warning(f"observed rejected reason=task_provider_mismatch "
                        f"credential={int(cred.id)} task={_obs_task} "
                        f"task_provider={_tpid} provider={_pid}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "observed task belongs to another provider"})
    _worker_id = f"credential:{int(cred.id)}"
    applied = _apply_sandbox_observed(body, cred, _worker_id)
    return {"status": "ok", "applied": applied, "sandbox_id": body.sandbox_id,
            "state": _state_of(body), "generation": int(body.generation or 0)}


def _state_of(body) -> str:
    return str(body.state or "running")


@router.post("/sandbox-observations")
def runtime_sandbox_observations(body: SandboxObservedBatchBody,
                                 cred: CredentialContext = Depends(_require_credential_ctx)):
    """Batch observed events from one Worker (token-derived worker_id)."""
    from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
    try:
        _allowed = set(sandbox_provider_ids_by_credential(int(cred.id)) or [])
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"code": 503, "message": "provider auth unavailable"}) from exc
    _worker_id = f"credential:{int(cred.id)}"
    accepted = rejected = 0
    for ev in (body.events or []):
        if str(ev.provider_id or "") not in _allowed:
            rejected += 1
            continue
        try:
            if _apply_sandbox_observed(ev, cred, _worker_id):
                accepted += 1
            else:
                rejected += 1
        except HTTPException:
            # P1-1：state 400 / task 403 必须显式返回，不能静默计入 rejected。
            raise
        except Exception:
            rejected += 1
    return {"status": "ok", "accepted": accepted, "rejected": rejected}


def _fill_probe_origin(job_id: str, sandbox_id: str, provider_id: str) -> None:
    """Attach probe origin/template/engine to a freshly-committed ledger row.

    Runs only after the sandbox-status write has committed, on a background thread:
    the cross-domain resolve (mgmt probe job) must never slow down or fail the
    data-plane state report. Attribution is enrichment, not a precondition.
    """
    try:
        from src.domains.contracts.sandbox_origin import get_sandbox_origin_port
        origin = get_sandbox_origin_port().resolve_probe_origin(
            str(job_id), str(provider_id or ""))
    except Exception as _e:  # noqa: BLE001 - enrichment failure must not break reporting
        log.warning(f"probe origin resolve skipped: {_e}")
        return
    if not origin:
        return
    try:
        # runtime owner connection via the registry: same DB as the endpoint write,
        # still correct when the runtime domain runs on a dedicated DSN.
        from src.kernel import db_registry as _dbreg
        with _dbreg.cursor_for("runtime", write=True) as c:
            # sandbox_id is the row identity: new probe rows carry no task id, and
            # legacy rows used task_id=probe:<job>. Match the row, not a fake task.
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET origin_kind='probe', origin_job_id=?, "
                "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END "
                "WHERE sandbox_id=?",
                (str(origin.origin_job_id), str(origin.template_id),
                 str(origin.engine_type), str(sandbox_id)),
            )
    except Exception as _e:  # noqa: BLE001
        log.warning(f"probe origin apply failed: {_e}")


def _audit_probe_origin_fill_failed(job_id: str, sandbox_id: str, provider_id: str,
                                    error: BaseException) -> None:
    """probe 归因回填后台任务失败的审计留痕（沿用 mgmt 既有审计通道，不新建表）。

    归因是 enrichment，失败不影响主流程；但静默丢失会让「这条沙箱来自哪次 probe」
    永远查不到，所以统一写一条 ``background_task_failed``（detail 只放标识与异常
    类型，不落凭据/请求体）。
    """
    try:
        from src.domains.mgmt.public import log_audit as _log_audit
        _log_audit("background_task_failed",
                   detail={"action": "probe_origin_fill_failed",
                           "job_id": str(job_id),
                           "sandbox_id": str(sandbox_id),
                           "provider_id": str(provider_id or ""),
                           "error_type": type(error).__name__,
                           "error": str(error)[:300]})
    except Exception as _audit_e:  # noqa: BLE001 - 审计失败不阻断主流程
        log.warning(f"probe origin fill audit failed job={job_id}: {_audit_e}")


def _schedule_probe_origin_fill(job_id: str, sandbox_id: str, provider_id: str) -> None:
    """Fire-and-forget probe attribution after the ledger row is committed (sync route).

    走统一后台任务包装（``spawn_background``），不再裸起 daemon 线程：句柄被保存、
    异常统一 log.error 并写审计，线程启动失败仍按原语义只告警（归因不是前置条件）。
    """
    try:
        spawn_background(
            _fill_probe_origin, str(job_id), str(sandbox_id), str(provider_id or ""),
            name=f"probe-origin:{job_id}"[:60],
            on_error=lambda exc, _name: _audit_probe_origin_fill_failed(
                job_id, sandbox_id, provider_id, exc))
    except Exception as _e:  # noqa: BLE001
        log.warning(f"probe origin thread start failed: {_e}")


# ---------------------------------------------------------------------------
# Probe sandbox-status authorization (Probe is not a Task)
# ---------------------------------------------------------------------------
# job_id -> (expires_monotonic, server-derived context). The provider binding and
# template of a probe job are immutable; the status only moves forward. Entries are
# cached **only for writable statuses** so an unknown/queued job can never poison the
# cache for the worker that legitimately claims it a moment later.
_PROBE_JOB_CTX_TTL_SEC = 60.0
_PROBE_JOB_CTX_MAX = 1024
# P2-2：只有 running 的 job 接受 sandbox-status 写入；终态一律不可再写。
_PROBE_JOB_ACTIVE_STATUS = ("running",)
_probe_job_ctx_cache: "collections.OrderedDict[str, tuple[float, dict]]" = collections.OrderedDict()
_probe_job_ctx_lock = threading.Lock()


def _probe_job_context(job_id: str) -> dict:
    """Mgmt-owned probe job identity for the probe sandbox-status write path.

    Cross-domain (mgmt) read, short-TTL cached per job_id (60s): a data-plane status
    report must not pay a cross-domain round trip on every create/kill, and the job is
    opaque to the worker. Fail-closed: any lookup error/timeout returns ``{}`` and the
    caller denies the write (never fail-open).
    """
    _jid = str(job_id or "").strip()
    if not _jid:
        return {}
    _now = time.monotonic()
    with _probe_job_ctx_lock:
        _hit = _probe_job_ctx_cache.get(_jid)
        if _hit and _hit[0] > _now:
            _probe_job_ctx_cache.move_to_end(_jid)
            return dict(_hit[1])
        if _hit:
            _probe_job_ctx_cache.pop(_jid, None)
    try:
        from src.domains.contracts.sandbox_control import sandbox_probe_job_context
        _ctx = sandbox_probe_job_context(_jid) or {}
    except Exception as _e:  # noqa: BLE001 - authority read failure = deny
        log.warning(f"probe sandbox-status: job authority lookup failed job={_jid}: {_e}")
        return {}
    if not _ctx or not str(_ctx.get("provider_id") or ""):
        return {}
    if str(_ctx.get("status") or "") in _PROBE_JOB_ACTIVE_STATUS:
        with _probe_job_ctx_lock:
            _probe_job_ctx_cache[_jid] = (_now + _PROBE_JOB_CTX_TTL_SEC, dict(_ctx))
            _probe_job_ctx_cache.move_to_end(_jid)
            while len(_probe_job_ctx_cache) > _PROBE_JOB_CTX_MAX:
                _probe_job_ctx_cache.popitem(last=False)
    return _ctx


def _probe_claim_identity_matches(job: dict, credential_id: int, worker_name: str) -> bool:
    """P2-1：probe job 身份校验。

    新 job 以落库 ``claim_credential_id`` 为准（同 provider 另一凭据也无法冒名）；
    旧 job（无该字段/为 0）只允许 ``claimed_by`` 与本次 worker_name 精确匹配，
    不放宽、不做 provider 级兜底。
    """
    try:
        _cid = int((job or {}).get("claim_credential_id") or 0)
    except (TypeError, ValueError):
        _cid = 0
    if _cid > 0:
        return _cid == int(credential_id)
    _claimed = str((job or {}).get("claimed_by") or "")
    return bool(_claimed) and _claimed == str(worker_name or "")


def _evict_probe_job_context(job_id: str) -> None:
    """P2-2：probe job 进入终态后主动失效 60s 身份缓存。"""
    _jid = str(job_id or "").strip()
    if not _jid:
        return
    with _probe_job_ctx_lock:
        _probe_job_ctx_cache.pop(_jid, None)


def _clear_probe_job_context_cache() -> None:
    """Test/ops hook: drop cached job identities (provider binding changes)."""
    with _probe_job_ctx_lock:
        _probe_job_ctx_cache.clear()


def _credential_provider_ids(cred: CredentialContext) -> set[str]:
    """Provider ids bound to this credential; 503 (deny) when the binding read fails."""
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_ids_by_credential
        return {str(x) for x in (sandbox_provider_ids_by_credential(int(cred.id)) or [])}
    except Exception as _e:  # noqa: BLE001 - fail closed: no binding list -> no write
        log.warning(f"sandbox-status: provider binding read failed "
                    f"credential={int(cred.id)}: {_e}")
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "error_code": "PROVIDER_AUTH_UNAVAILABLE",
                    "message": "provider binding lookup unavailable"}) from _e


def _apply_killed_status(c, body, *, worker_id: str, now: str, obs: str,
                         expected_provider_id: str = "") -> tuple[bool, str, bool]:
    """把 ``state=killed`` 落到台账。返回 ``(applied, row_state, idempotent)``。

    [P0 2026-12-18] terminal 是权威终态：只要当前行仍 live（creating/running）就写 killed，
    不受上报里较小的 generation 影响——worker 的 generation 取自它自己的本地沙箱账本，
    可能落后于 observed 通道推进的主控代次；旧条件会让「平台箱已销毁」的行永久停在
    running（killed 返回 200、rowcount=0，上报方以为成功）。generation 只用于
    running/creating 的乱序防护，terminal 行不参与旧代次丢弃。

    rowcount=0 时必须区分「已 terminal（幂等）」与「仍 live 但竞争未命中 / 行缺失」：
    后者返回 applied=False，调用方据此留 warning，绝不冒充 applied=True。

    ``expected_provider_id`` 非空时（Probe 路由）只允许终止该 provider 的行，避免知道
    别的 sandbox_id 就能跨 provider 打终态。
    """
    from src.kernel.sandbox_states import LIVE_SANDBOX_STATES, TERMINAL_SANDBOX_STATES
    _sid = str(getattr(body, "sandbox_id", "") or "")
    _gen = max(0, int(getattr(body, "generation", 0) or 0))
    _live_now = tuple(sorted(LIVE_SANDBOX_STATES))
    _ph = ",".join("?" * len(_live_now))
    # P1-3：非空 provider 行必须与权威 provider 一致；空 provider 的 legacy 行
    # 允许本次上报认领（写入时同样限定 live 状态）。
    _provider_clause = (" AND (provider_id=? OR provider_id='')"
                        if expected_provider_id else "")
    _provider_args = (str(expected_provider_id),) if expected_provider_id else ()
    c.execute(
        "UPDATE grape_t_cloud_sandboxes SET state='killed', last_refresh_at=?, "
        "observed_at=?, worker_id=?, "
        "generation=CASE WHEN ?>generation THEN ? ELSE generation+1 END, "
        "desired_state=CASE WHEN ?!='' THEN ? ELSE desired_state END, "
        "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END "
        f"WHERE sandbox_id=? AND state IN ({_ph}){_provider_clause}",
        (now, obs, worker_id, _gen, _gen,
         getattr(body, "desired_state", "") or "killed",
         getattr(body, "desired_state", "") or "killed",
         getattr(body, "error", "") or "", (getattr(body, "error", "") or "")[:300],
         _sid, *_live_now, *_provider_args),
    )
    if int(getattr(c, "rowcount", 0) or 0) > 0:
        return True, "killed", False
    c.execute("SELECT state FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (_sid,))
    _row = c.fetchone()
    _state = str((_row[0] if _row else "") or "")
    return False, _state, _state in TERMINAL_SANDBOX_STATES


# P1-3（2026-12-19）：status 上报允许的台账状态（其余一律 400，防任意字符串落库）。
_REPORTABLE_SANDBOX_STATES = frozenset({
    "creating", "running", "killed", "lost", "kill_failed", "setup_failed",
})


def _task_provider_context(task_id: str) -> dict:
    """任务 -> 权威归属 {provider_id, issue_id, repo_key}（P1-3）。

    数据面 body 不再直写 issue_id/repo_key/provider_id：它们由任务行与其 runtime
    的 provider_id 派生。表缺失（单库 legacy / 测试拓扑）返回 {} 表示无派生上下文；
    其它 DB 异常向上抛（fail-closed，不静默当“无归属”）。
    """
    if not str(task_id or "").strip():
        return {}
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT t.issue_id, t.repo_key, t.runtime_id, r.provider_id "
                      "FROM agent_tasks t LEFT JOIN agent_runtimes r ON r.id=t.runtime_id "
                      "WHERE t.id=?", (str(task_id),))
            row = c.fetchone()
    except Exception as _e:
        _msg = str(_e).lower()
        if "no such table" in _msg or "doesn't exist" in _msg or "1146" in _msg:
            return {}
        raise
    if not row:
        return {}
    return {"provider_id": str(row[3] or ""), "issue_id": str(row[0] or ""),
            "repo_key": str(row[1] or ""), "runtime_id": row[2] or 0}


def _sandbox_row_provider(c, sandbox_id: str) -> str:
    """已存在台账行的 provider_id（行不存在返回 None）。"""
    c.execute("SELECT provider_id FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
              (str(sandbox_id or ""),))
    row = c.fetchone()
    return None if row is None else str(row[0] or "")


def _apply_sandbox_status_write(*, task_id: str, body: SandboxStatusBody,
                                cred: CredentialContext, created_by: int,
                                origin_kind: str, origin_job_id: str,
                                probe: bool = False,
                                expected_provider_id: str = "") -> dict:
    """Single ledger-write path shared by the task and probe sandbox-status routes.

    调用方已完成授权与服务端派生（provider/template/origin），这里只负责落台账：
    - ``task_id`` 是真任务 id；Probe 行为 ``""``，身份由 origin_kind/origin_job_id 承载；
    - killed 是权威终态（P0 语义），live 行直接收口；
    - 非 live 行不被续租复活；
    - 台账提交后才异步补 probe 归属，绝不阻塞上报。
    """
    _now = datetime.now(timezone.utc).isoformat()
    _created = False
    _applied = False
    _write_ok = False
    _ledger_state = ""
    # live 词表取 kernel 单一来源：creating/running 之外的状态（killed/lost/stale/
    # orphaned/kill_failed）都不由 status 上报推进。
    _live_states = tuple(sorted(LIVE_SANDBOX_STATES))
    _ph_live = ",".join("?" * len(_live_states))
    # 表 owner=runtime（configs/table_ownership.json）。本端点在 runtime 域进程内运行，
    # 写走进程主库即属主库，不做跨域写；读侧（列表/kill/计数）才需按域解析兜底历史落库。
    _worker_id = f"credential:{int(cred.id)}"
    _tpl_id, _engine_type = body.template_id, body.engine_type
    if str(body.state or "") not in _REPORTABLE_SANDBOX_STATES:
        log.warning(f"sandbox-status rejected reason=invalid_state "
                    f"credential={int(cred.id)} sandbox={body.sandbox_id or '-'} "
                    f"state={str(body.state or '-')[:32]}")
        raise HTTPException(status_code=400, detail={
            "code": 400, "error_code": "SANDBOX_STATE_INVALID",
            "message": "unsupported sandbox state"})
    try:
        # P1-3：同一 sandbox_id 已存在时，provider 必须一致（空 provider 的
        # legacy 行允许本次上报认领并补齐 provider；跨 provider 一律 403）。
        with db_lock:
            _c0 = db.cursor()
            _row_pid = _sandbox_row_provider(_c0, body.sandbox_id)
        if _row_pid is not None and expected_provider_id \
                and _row_pid and _row_pid != str(expected_provider_id):
            log.warning(f"sandbox-status rejected reason=provider_mismatch "
                        f"credential={int(cred.id)} sandbox={body.sandbox_id or '-'} "
                        f"row_provider={_row_pid} expected={expected_provider_id}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "sandbox row belongs to another provider"})
        if body.state == 'killed':
            # [P0 2026-12-18] terminal 权威：live 行直接写 killed，不做 generation 旧代次丢弃；
            # 见 ``_apply_killed_status``。rowcount=0 不再冒充 applied=True。
            with db_lock:
                c = db.cursor()
                _obs = (body.observed_at or _now)[:64]
                _applied, _ledger_state, _idempotent = _apply_killed_status(
                    c, body, worker_id=_worker_id, now=_now, obs=_obs,
                    expected_provider_id=expected_provider_id)
                db.commit()
            if _applied:
                _record_lifecycle_event_safely(task_id, body, _now, created=False)
            elif not _idempotent:
                log.warning(f"sandbox-status: killed not applied for "
                            f"{body.sandbox_id or '-'}: row_state={_ledger_state or 'missing'} "
                            f"gen={int(body.generation or 0)}")
            if _idempotent:
                return {"status": "ok", "applied": False, "state": _ledger_state or "killed",
                        "idempotent": True}
            return {"status": "ok", "applied": _applied,
                    "state": _ledger_state or ("killed" if _applied else "")}
        with db_lock:
            c = db.cursor()
            # 同一 task 的新沙箱让旧 live 行 stale。Probe 行没有 task 身份（task_id=''），
            # 这条 sweep 绝不能按空 task_id 去 stale 别人的行。
            if task_id:
                _sweep_provider = (" AND (provider_id=? OR provider_id='')"
                                   if expected_provider_id else "")
                _sweep_args = ((task_id, body.sandbox_id) + ((str(expected_provider_id),)
                                if expected_provider_id else ()))
                c.execute(
                    "UPDATE grape_t_cloud_sandboxes SET state='stale' "
                    "WHERE task_id=? AND state IN ('running', 'creating') AND sandbox_id != ?"
                    + _sweep_provider, _sweep_args)
            from src.kernel.sandbox_uid import new_row_uid as _nru_cs
            _gen = max(0, int(body.generation or 0)) or 1
            _obs = (body.observed_at or _now)[:64]
            # [P1 2026-12-19] Probe 回填若缺 template_id，不得静默落一条“正常”箱行：
            # 建档即明确 setup_failed 并留可检索原因（后续状态上报不会再推进非 live 行）。
            _ins_state, _ins_error = body.state, (body.error or "")
            if probe and not str(body.template_id or "").strip():
                _ins_state = "setup_failed"
                _ins_error = ("probe status missing template_id; refusing normal ledger row "
                              f"(reported state={body.state or '-'})")[:500]
                log.warning(f"sandbox-status: probe {body.sandbox_id or '-'} has no template_id; "
                            f"recorded setup_failed")
            c.execute(
                "INSERT OR IGNORE INTO grape_t_cloud_sandboxes "
                "(id, issue_id, repo_key, sandbox_id, provider, provider_id, state, created_at, "
                "last_refresh_at, agent_installed, task_id, created_by, template_id, "
                "template_name, engine_type, last_error, desired_state, observed_at, worker_id, "
                "generation, origin_kind, origin_job_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_nru_cs(), body.issue_id, body.repo_key, body.sandbox_id, body.provider,
                 body.provider_id or "", _ins_state, _now, _now, body.agent_installed,
                 task_id, created_by or 0, _tpl_id, body.template_name,
                 _engine_type, _ins_error, body.desired_state or _ins_state,
                 _obs, _worker_id, _gen, origin_kind, origin_job_id),
            )
            _created = c.rowcount == 1
            _gen = max(0, int(body.generation or 0))
            _obs = (body.observed_at or _now)[:64]
            c.execute(
                "UPDATE grape_t_cloud_sandboxes SET provider=?, state=?, last_refresh_at=?, "
                "agent_installed=?, "
                # 首报可能漏 provider_id（旧 worker / 异步上报分支），后续续租必须能补写；
                # 已有值不被覆盖，避免一次空上报把已知归属抹掉。
                # body 缺省时回退到任务派生的 expected_provider_id（Probe/异步路径）。
                "provider_id=CASE WHEN provider_id IS NOT NULL AND provider_id!='' "
                "THEN provider_id WHEN ?!='' THEN ? ELSE ? END, "
                "template_id=CASE WHEN template_id='' THEN ? ELSE template_id END, "
                "template_name=CASE WHEN template_name='' THEN ? ELSE template_name END, "
                "engine_type=CASE WHEN engine_type='' THEN ? ELSE engine_type END, "
                "last_error=CASE WHEN ?!='' THEN ? ELSE last_error END, "
                "observed_at=?, worker_id=?, "
                "origin_kind=CASE WHEN origin_kind IN ('', 'unknown') THEN ? ELSE origin_kind END, "
                "origin_job_id=CASE WHEN origin_kind IN ('', 'unknown') THEN ? ELSE origin_job_id END, "
                "generation=CASE WHEN ?>0 THEN ? ELSE generation+1 END, "
                "desired_state=CASE WHEN ?!='' THEN ? ELSE desired_state END "
                f"WHERE sandbox_id=? AND state IN ({_ph_live}) "
                + ("AND (provider_id=? OR provider_id='')" if expected_provider_id else "")
                + " AND (?=0 OR ?>generation OR (?=generation AND state=?))",
                (body.provider, body.state, _now, body.agent_installed,
                 body.provider_id or "", body.provider_id or "",
                 str(expected_provider_id or ""),
                 body.template_id, body.template_name, body.engine_type,
                 body.error or "", body.error or "", _obs, _worker_id,
                 origin_kind, origin_job_id,
                 _gen, _gen, body.desired_state or "", body.desired_state or "",
                 body.sandbox_id) + _live_states
                + ((str(expected_provider_id),) if expected_provider_id else ())
                + (_gen, _gen, _gen, body.state))
            # 新建行本身即应用成功；SQLite UPDATE 对「值未变化」的 rowcount 可能为 0，
            # 不能据此把首次创建判成未应用。
            _applied = bool(_created) or int(getattr(c, "rowcount", 0) or 0) > 0
            c.execute("SELECT state, generation FROM grape_t_cloud_sandboxes WHERE sandbox_id=?",
                      (body.sandbox_id,))
            _row = c.fetchone()
            _ledger_state = str((_row[0] if _row else "") or "")
            db.commit()
            _write_ok = True
    except HTTPException:
        # P1-3：跨 provider / 非法状态是明确的拒绝语义，必须冒泡为 403/400，
        # 不能被下面的宽 except 吞成 200 {"status":"error"}。
        raise
    except Exception as e:
        log.warning(f"sandbox-status write failed: {e}")
        return {"status": "error", "detail": str(e)}
    # 台账已提交后才补归属：跨域查询（mgmt probe job）走后台线程，不阻塞上报。
    # 仅首建行触发一次；后续 template/engine 由 probe 成功的 bind 契约补齐。
    if _write_ok and _created and probe and str(body.sandbox_id or ""):
        _schedule_probe_origin_fill(
            str(origin_job_id), str(body.sandbox_id), str(body.provider_id or ""))
    if not _applied:
        log.warning(f"sandbox-status: report not applied for {body.sandbox_id}: "
                    f"ledger state={_ledger_state or '-'} (only live rows advance)")
    # 平台侧生命周期事件采集（在台账写成功后落，失败不阻断上报）。
    _record_lifecycle_event_safely(task_id, body, _now, created=_created)
    return {"status": "ok", "applied": _applied, "state": _ledger_state}


@router.post("/tasks/{task_id}/sandbox-status")
def runtime_sandbox_status(task_id: str, body: SandboxStatusBody, cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] cloud_worker 上报**任务**沙箱创建/状态变更（写 grape_t_cloud_sandboxes）。

    - state=killed → UPDATE state='killed'（P2-14：不 DELETE，防 fire-and-forget 乱序复活）
    - 新沙箱创建 → 同 task_id 旧 running/creating 标 stale
    - INSERT OR IGNORE + UPDATE（只推进 live 行）

    [架构修正 2026-12-19] Probe 不是 Task：``probe:<job_id>`` 曾把探针塞进本端点，既绕过
    task 授权又把假 task 身份写进台账。现在 Probe 走
    ``POST /api/runtime/probe-jobs/{job_id}/sandbox-status``；本端点对 ``probe:`` 前缀
    明确 410 USE_PROBE_ENDPOINT（旧 Worker 只会收到明确错误，不会越权写入）。
    provider_id 非空时必须是本 credential 绑定的 provider（空值保持本地/非云任务兼容）。
    """
    _tid = str(task_id)
    if _tid.startswith("probe:"):
        log.warning(f"sandbox-status rejected reason=use_probe_endpoint "
                    f"credential={int(cred.id)} task={_tid}")
        raise HTTPException(status_code=410, detail={
            "code": 410, "error_code": "USE_PROBE_ENDPOINT",
            "message": "probe sandbox-status must use "
                       "POST /api/runtime/probe-jobs/{job_id}/sandbox-status"})
    _task_user_id = _check_task_access(_tid, cred)
    # P1-3：任务归属由 ``agent_tasks.runtime_id -> agent_runtimes.provider_id`` 派生，
    # 不允许因 body.provider_id 空而跳过作用域；body 与派生物冲突直接 403。
    _tctx = _task_provider_context(_tid)
    _derived_pid = str(_tctx.get("provider_id") or "")
    _pid = str(body.provider_id or "")
    if _derived_pid:
        if _pid and _pid != _derived_pid:
            log.warning(f"sandbox-status rejected reason=derived_provider_mismatch "
                        f"credential={int(cred.id)} task={_tid} "
                        f"body_provider={_pid} derived={_derived_pid}")
            raise HTTPException(status_code=403, detail={
                "code": 403, "error_code": "SANDBOX_PROVIDER_MISMATCH",
                "message": "provider_id does not match the task's runtime provider"})
        body.provider_id = _derived_pid
        _pid = _derived_pid
    if _pid and _pid not in _credential_provider_ids(cred):
        log.warning(f"sandbox-status rejected reason=provider_not_bound "
                    f"credential={int(cred.id)} task={_tid} provider={_pid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROVIDER_NOT_BOUND",
            "message": "provider not bound to this credential"})
    # issue/repo 从已校验任务派生，禁止 body 直写（防伪造归属）。
    if _tctx:
        body.issue_id = str(_tctx.get("issue_id") or "")
        body.repo_key = str(_tctx.get("repo_key") or "")
    return _apply_sandbox_status_write(
        task_id=_tid, body=body, cred=cred, created_by=_task_user_id,
        origin_kind="task", origin_job_id=_tid,
        expected_provider_id=_derived_pid)


@router.post("/probe-jobs/{job_id}/sandbox-status",
             operation_id="runtime_probe_job_sandbox_status",
             summary="Report sandbox lifecycle for a claimed probe job")
def runtime_probe_job_sandbox_status(job_id: str, body: SandboxStatusBody,
                                     cred: CredentialContext = Depends(_require_credential_ctx)):
    """Probe 数据面状态上报（独立路由；Probe 是 Job，不是 Task）。

    授权与服务端派生：
    1. job 必须存在（``sandbox_probe_job_context``），由 mgmt 域权威给出 provider/模板；
    2. job.provider_id 必须绑定在本 rta credential 上——知道 job id 也不能跨 provider 写；
    3. body.provider_id 非空时必须等于 job.provider_id；为空则用 job.provider_id，
       绝不信任空白（服务端派生）；
    4. 只有 running/succeeded 的 job 接受上报（创建/终态窗口），其他 status 409；
    5. origin_kind=probe / origin_job_id=job_id / template 由服务端写；台账 task_id=''，
       不再伪造 ``probe:<job_id>`` task 身份。
    任何不满足 → 403/404/409，拒绝写台账。
    """
    _jid = str(job_id or "").strip()
    # D/P2-5：写路径不再使用 60s 身份缓存做授权/状态判断；每次回源 mgmt。
    from src.domains.contracts.sandbox_control import sandbox_probe_job_context
    try:
        _ctx = sandbox_probe_job_context(_jid)
    except Exception as _ctx_e:  # noqa: BLE001 - 权威读失败 fail-closed，不 500
        log.warning(f"probe sandbox-status job lookup failed job={_jid}: {_ctx_e}")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
            "message": "probe job not found"})
    if not _ctx:
        log.warning(f"probe sandbox-status rejected reason=job_not_found "
                    f"credential={int(cred.id)} job={_jid or '-'}")
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
            "message": "probe job not found"})
    # P2-4/P2-5：写台账前回源 job 最新状态/claim 身份（缓存只用于模板展示）；
    # 终态或身份不符一律拒绝，避免同 provider 另一凭据拿 job_id 写台账。
    from src.domains.contracts.sandbox_control import sandbox_probe_job_provider
    _fresh = sandbox_probe_job_provider(_jid) or {}
    if not _fresh:
        _evict_probe_job_context(_jid)
        raise HTTPException(status_code=404, detail={
            "code": 404, "error_code": "PROBE_JOB_NOT_FOUND",
            "message": "probe job not found"})
    _worker_name = (cred.owner_name or cred.owner_id
                     or f"credential-{cred.id}")
    if not _probe_claim_identity_matches(_fresh, cred.id, _worker_name):
        log.warning(f"probe sandbox-status rejected reason=claim_identity_mismatch "
                    f"credential={int(cred.id)} job={_jid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    _job_pid = str(_fresh.get("provider_id") or _ctx.get("provider_id") or "")
    _bound = _credential_provider_ids(cred)
    if _job_pid not in _bound:
        log.warning(f"probe sandbox-status rejected reason=provider_not_bound "
                    f"credential={int(cred.id)} job={_jid} provider={_job_pid or '-'}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROVIDER_NOT_BOUND",
            "message": "provider not bound to this credential"})
    _body_pid = str(body.provider_id or "")
    if _body_pid and _body_pid != _job_pid:
        log.warning(f"probe sandbox-status rejected reason=provider_mismatch "
                    f"credential={int(cred.id)} job={_jid} provider={_job_pid} "
                    f"body_provider={_body_pid}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_PROVIDER_MISMATCH",
            "message": "provider_id does not match this probe job"})
    _job_status = str(_fresh.get("status") or _ctx.get("status") or "")
    if _job_status not in _PROBE_JOB_ACTIVE_STATUS:
        _evict_probe_job_context(_jid)
        log.warning(f"probe sandbox-status rejected reason=job_not_active "
                    f"credential={int(cred.id)} job={_jid} provider={_job_pid} "
                    f"status={_job_status or '-'}")
        raise HTTPException(status_code=409, detail={
            "code": 409, "error_code": "PROBE_JOB_NOT_ACTIVE",
            "message": f"probe job status {_job_status or 'unknown'} cannot write ledger"})
    # 服务端派生：provider 必填（不信任空值），模板优先取 job 行；job 缺模板引用时
    # 保留上报值，落库前的 empty-template 守卫仍会把它记成 setup_failed。
    body.provider_id = _job_pid
    _tpl_ref = str(_ctx.get("template_ref") or "")
    if _tpl_ref:
        body.template_id = _tpl_ref
    _tpl_name = str(_ctx.get("template_name") or "")
    if _tpl_name:
        body.template_name = _tpl_name
    # Probe 行没有 issue/repo 归属：服务端清空，不让数据面伪造任务上下文。
    body.issue_id = ""
    body.repo_key = ""
    return _apply_sandbox_status_write(
        task_id="", body=body, cred=cred, created_by=0,
        origin_kind="probe", origin_job_id=_jid, probe=True,
        expected_provider_id=_job_pid)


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
            # 不直连进程库（三库拓扑下进程库未必是本域库， 口径）。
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
            from src.domains.contracts import sandbox_control as _mg_prov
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


def _is_platform_admin_user(user: dict) -> bool:
    """平台管理员判定（管理台 JWT / 历史 is_admin 标记）。"""
    u = user or {}
    return str(u.get("token_type") or "") == "admin" or bool(u.get("is_admin"))


def _cloud_sandbox_visible_repo_keys(user: dict):
    """P1-4：非管理员可列的仓库集合；None=全量，[]=无权限，list=过滤集合。"""
    if _is_platform_admin_user(user):
        return None
    uid = str((user or {}).get("id") or "")
    if not uid:
        return []
    try:
        from src.domains.mgmt.public import get_managed_repos
        repos = get_managed_repos(uid) or []
    except Exception as _e:  # noqa: BLE001 - 归属读失败 fail-closed
        log.warning(f"cloud-sandboxes: managed_repos read failed user={uid}: {_e}")
        return []
    keys = set()
    for r in repos:
        k = str((r or {}).get("repo_key") or "")
        if k:
            keys.add(k)
            if ":" in k:
                keys.add(k.split(":", 1)[1])
    return sorted(keys)


def _user_may_manage_provider(user: dict, provider_id: str) -> bool:
    """P1-4：kill 时校验 provider 归属（平台管理员或 provider owner 本人）。"""
    if _is_platform_admin_user(user):
        return True
    _pid = str(provider_id or "")
    if not _pid:
        return False
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_owner_context
        _owner = sandbox_provider_owner_context(_pid) or {}
    except Exception as _e:  # noqa: BLE001 - fail-closed
        log.warning(f"kill cloud sandbox: provider owner lookup failed provider={_pid}: {_e}")
        return False
    _rid = int(_owner.get("runtime_credential_id") or 0)
    _username = str((user or {}).get("username") or "")
    if _rid:
        _ctx = _credential_owner_contexts([_rid]).get(_rid) or {}
        return bool(_username) and str(_ctx.get("owner_name") or "") == _username
    _updated_by = str(_owner.get("updated_by") or "")
    return bool(_updated_by) and _updated_by == _username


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

    # [A1 修复 2026-11-28] 列表读路径不再触发 reconcile 写副作用。原实现在这里「读即修正」
    # （任何 require_no_session_token 调用者都能以 GET 触发全局台账 UPDATE，且早于仓库
    # 鉴权）。僵尸行清理收敛到吊销门禁触发（settings.py revoke 链的
    # reconcile_stale_cloud_sandboxes）；列表页如实列出真实状态（含未清理的僵尸行），
    # GET 保持安全/幂等。

    extra_conditions = []
    extra_params = []
    # 归属（configs/table_ownership.json）：grape_t_cloud_sandboxes 归 runtime，
    # user_accounts / grape_t_sandbox_provider_config 归 mgmt；agent_tasks /
    # agent_runtimes / runtime_credentials 归 runtime。单条跨域 JOIN 在分库下必然
    # 1146，故拆成「沙箱单表分页计数 + runtime 侧富化 + mgmt public 补 owner/provider
    # 名」；每段用 _fetch_across_domains 读 runtime owner 域（A14：读桥退役，
    # 不再 1146 回退历史 mgmt）。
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
    if not repo_key:
        # P1-4：无 repo_key 不再全量；按用户 managed_repos 收敛（admin 仍全量）。
        _visible = _cloud_sandbox_visible_repo_keys(user)
        if _visible is not None:
            if not _visible:
                return {"total": 0, "page": page, "page_size": page_size, "sandboxes": []}
            extra_conditions.append(
                "s.repo_key IN (" + ",".join(["?"] * len(_visible)) + ")")
            extra_params.extend(_visible)
    extra_where = (" AND " + " AND ".join(extra_conditions)) if extra_conditions else ""
    # 沙箱表 owner=runtime：域序必须 runtime 优先，否则会先读历史 mgmt 空表 → total=0
    # 遮蔽真实数据（）。保留 mgmt 作为 1146 回退，兼容迁移前的历史落库位置。
    # JOIN 要求同库，三库拓扑下必须拆：这里只查本域单表，两个 mgmt 列留 NULL 占位，
    # 由下面的富化段批量补齐（列数与顺序保持不变，下游下标不动）。
    _domains = ("runtime",)
    _sel = (
        "SELECT s.sandbox_id, s.issue_id, s.repo_key, s.provider, s.provider_id, s.state, "
        "s.agent_installed, s.kill_attempts, s.created_at, s.last_refresh_at, "
        "s.task_id, s.created_by, NULL, "
        "s.template_id, s.template_name, s.engine_type, s.last_error, "
        "NULL, s.desired_state, s.observed_at, s.worker_id, "
        "s.generation "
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

    # runtime 侧富化：event_seq / 引擎名 / runtime_info / 凭据名（provider 跟随改名）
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
    # 两个跨域列改为批量补齐（原 LEFT JOIN 的等价物；无匹配 → 空，保持 LEFT 语义）
    _u_map: dict = {}
    _pcred_map: dict = {}
    _owner_ids = [r[11] for r in _rows if r[11]]
    _prov_ids = [r[4] for r in _rows if r[4]]
    if _owner_ids or _prov_ids:
        from src.domains.mgmt import public as _mg_sb
        if _owner_ids:
            _u_map = _mg_sb.usernames_by_ids(_owner_ids)
        if _prov_ids:
            from src.domains.contracts.sandbox_control import                 sandbox_provider_credential_ids as _sc_pcids
            _pcred_map = _sc_pcids(_prov_ids)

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
            # provider 显示 = 凭据名（跟随改名；无凭据/空名回落建箱快照 s.provider）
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
            "desired_state": (r[18] or ""),
            "observed_state": (r[5] or ""),
            "observed_at": (r[19] or ""),
            "worker_id": (r[20] or ""),
            "generation": int(r[21] or 0),
        })

    from src.domains.runtime.public import sandbox_freshness
    for _sb in sandboxes:
        _sb["freshness"] = sandbox_freshness(_sb.get("observed_at") or "")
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
               summary="Kill cloud sandbox",
               description=("Kill a cloud sandbox by sandbox_id. Terminal sandbox "
                            "states return 200 already_killed; kill_failed returns "
                            "200 kill_pending (retry in progress); orphaned rows "
                            "return 409 not_killable (no live sandbox to kill)."),
               responses={200: {"description": "killed / already_killed / kill_pending"},
                           409: {"description": "not_killable: sandbox row is orphaned, nothing to kill"}})
@audited
def runtime_kill_cloud_sandbox(
        sandbox_id: str,
        user: dict = Depends(require_no_session_token_or_admin)):
    """[沙箱迁移] 强杀云沙箱。BOLA 校验后调 provider.kill_sandbox。"""
    from src.api.deps import check_repo_write_access
    # [provider 列语义修复 2026-10-30] grape_t_cloud_sandboxes.provider 列存引擎名第三段
    # (=凭据名规整化, 实测 'cubesandbox-s1')——非 registry 的 platform 键。
    # 统一经 provider_id JOIN spc.platform 取键(与模板检查链路同款修法);
    # provider_id 缺失的旧行回退 provider 列原文(可能仍失败, 报错可见)。
    # 原 SQL LEFT JOIN spc.platform（跨域）→ 拆成本域单表 + mgmt public 补 platform。
    # 表 owner=runtime：A14 取代 语义——读桥退役，读/写均收敛 runtime 单源，
    # 历史 mgmt 落库位置不再兜底（读 mgmt、写 runtime 的不一致窗口随读桥一并消除）。
    _kill_rows, _hit_domain = _fetch_across_domains_with_hit(
        "SELECT provider, state, repo_key, provider_id "
        "FROM grape_t_cloud_sandboxes WHERE sandbox_id=?", (sandbox_id,), ("runtime",))
    row = _kill_rows[0] if _kill_rows else None
    if not row:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "sandbox not found"})
    _platform_key = ""
    if row[3]:
        try:
            from src.domains.contracts import sandbox_control as _mg_plat
            _platform_key = _mg_plat.sandbox_provider_platform(row[3])
        except Exception as _e:  # noqa: BLE001 - 补不到就回退 provider 列原文
            log.warning(f"kill cloud sandbox: platform lookup failed ({_e})")
    provider_name, state, sandbox_repo_key = _platform_key or row[0], row[1], row[2] or ""
    if sandbox_repo_key:
        check_repo_write_access(user, sandbox_repo_key, "repo.task.cancel")
    elif not _is_platform_admin_user(user):
        # P1-4：无仓库归属的行不允许普通用户直接 kill（无法证明归属）。
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "SANDBOX_KILL_FORBIDDEN",
            "message": "sandbox has no repo_key; only platform admin may kill it"})
    # P1-4：即使是仓库可见，也必须是 provider owner/管理员才能强杀。
    if not _user_may_manage_provider(user, str(row[3] or "")):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "SANDBOX_PROVIDER_NOT_OWNED",
            "message": "only the provider owner may kill this sandbox"})
    # kill 是「确保已停止」语义，按台账状态区分平台箱是否确定已销毁：
    # - killed/lost：沙箱确定死亡（ABNORMAL_TERMINAL），台账已终结，再调平台只会把
    # 终态改写掉 → 幂等回 200 already_killed。
    # - kill_failed：本轮杀箱失败，平台箱可能仍活；重试由沙箱孤儿清扫每轮负责，路由
    # 侧不重复发起 → 回 200 kill_pending 并保留 state 作为失败原因，不得与确定死亡
    # 同状态，否则调用方无法区分「已经没了」和「没杀掉」。
    # - stale：被同 task 新箱取代的历史行（吊销懒清扫/same-task 取代均不清 provider_id），
    # 平台旧箱可能仍存活 → 继续走平台 kill。

    # - orphaned：凭据吊销后 provider_id 已清零，平台箱可能仍活着却无凭据可调；台账行
    # 保留即用户去平台手动清理的对账依据 → 回 409 可区分语义，不伪「已杀」。
    # kill 是破坏性终态操作，幂等命中与实际生效都必须留结构化事件痕
    # （engine_change_event 同风格，JSON 单行可检索），事后对账才有链路。
    def _log_kill_event(status: str, extra: "dict | None" = None):
        _ev = {"sandbox_id": sandbox_id, "status": status, "state": state,
               "actor": str(user.get("id", ""))}
        if extra:
            _ev.update(extra)
        log.info("sandbox_kill_event: " + json.dumps(_ev, ensure_ascii=False))

    if state in ABNORMAL_TERMINAL_SANDBOX_STATES:
        _log_kill_event("already_killed")
        return {"status": "already_killed", "state": state}
    if state in KILL_RETRY_SANDBOX_STATES:
        _log_kill_event("kill_pending")
        return {
            "status": "kill_pending",
            "state": state,
            "message": "previous kill attempt failed; retry is owned by the sandbox orphan sweep",
        }
    if state == "orphaned":
        _log_kill_event("not_killable", {"reason": "provider credential revoked"})
        raise HTTPException(status_code=409, detail={
            "code": 409, "status": "not_killable", "state": state,
            "message": "provider credential revoked; platform sandbox cleanup is manual",
            "reconciliation": "grape_t_cloud_sandboxes row preserved as orphaned",
        })
    try:
        # Worker-pull only（文档 §10.23）：控制面只入队 + 有界等待 Worker 结果，
        # 平台 kill 只发生在 Worker 侧；没有在线 Worker → 409，不回落 mgmt 直连。
        from src.domains.mgmt.public import (
            get_sandbox_worker_job as _get_kill_job,
            run_sandbox_worker_job as _run_kill_job,
        )
        _kr = _run_kill_job(str(row[3] or ""), "kill_sandbox",
                            created_by=str(user.get("username") or ""),
                            timeout_sec=120,
                            payload={"sandbox_id": sandbox_id})
        if not _kr.get("ok"):
            _kj = _get_kill_job(str(_kr.get("job_id") or "")) or {}
            if str(_kj.get("status") or "") == "queued":
                raise HTTPException(status_code=409, detail={
                    "code": 409, "error_code": "NO_SANDBOX_EXECUTOR",
                    "message": "no online Worker can execute kill_sandbox for this provider; "
                               "the job stays queued until a Worker claims it"})
            raise HTTPException(status_code=503, detail={
                "code": 503,
                "message": _kr.get("error") or "worker kill job failed; worker update required"})
        _kres = _kr.get("result") or {}
        success = str(_kres.get("status") or "") == "killed"
        _provider_label = str(_kres.get("provider") or provider_name or "")
        if success:
            # A14 取代 语义（2026-11-28）：读/写均 runtime 单源。
            _now_iso = datetime.now(timezone.utc).isoformat()
            try:
                _updated = _mark_sandbox_killed_on_domain("runtime", sandbox_id, _now_iso)
            except Exception as _e:  # noqa: BLE001
                _updated = 0
                log.warning(f"kill writeback to runtime failed for {sandbox_id}: {_e}")
            if not _updated:
                # 平台箱已销毁（Worker 回报 killed）、台账未回写：破坏性动作确已发生，
                # 此分支自证留痕，否则事后只剩 500 响应文本。
                _log_kill_event("killed_ledger_writeback_failed",
                                {"provider": _provider_label})
                _msg = (f"worker killed sandbox {sandbox_id} but ledger row "
                        f"update failed in runtime domain")
                raise HTTPException(status_code=500, detail={"code": 500, "message": _msg})
            _log_kill_event("killed", {"provider": _provider_label})
            return {"status": "killed"}
        # [S-C5] 强杀失败必须回写台账：state='kill_failed' +
        # kill_attempts+1 + last_refresh_at 刷新（UI/门禁依赖该状态收敛）。
        _now_fail = datetime.now(timezone.utc)
        _written = _write_kill_failed_runtime_only(
            sandbox_id, _now_fail.isoformat(),
            error="worker kill_sandbox job returned failure")
        if not _written:
            log.warning(f"kill_failed writeback missed ledger row for {sandbox_id} "
                        f"(runtime domain)")
        _log_kill_event("kill_failed", {"kill_attempts_updated": bool(_written)})
        return {"status": "kill_failed",
                "kill_attempts_updated": bool(_written)}
    except HTTPException:
        raise
    except Exception as e:
        # 平台调用抛错时箱是否已销毁未知，同属破坏性路径：留一条 kill_error 事件，
        # 供事后按 sandbox_id 与平台侧对账（异常原文沿用既有 warning 的写法）。
        _log_kill_event("kill_error", {"error": str(e)[:200]})
        log.warning(f"kill cloud sandbox {sandbox_id} failed: {e}")
        raise HTTPException(status_code=500, detail={"code": 500, "message": str(e)})


@router.post("/tasks/{task_id}/proxy-token")
@audited
def runtime_issue_proxy_token(task_id: str, cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] cloud_worker 签发 proxy token（本地 HMAC 签发，零 DB——
    阶段 3 C4 票行停写后本端点不再落表）。"""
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
@audited
def runtime_revoke_proxy_token(task_id: str, cred: CredentialContext = Depends(_require_credential_ctx)):
    """[沙箱迁移] cloud_worker 撤销 proxy token（写失效名单——阶段 3 C3）。"""
    _check_task_access(task_id, cred)
    try:
        from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
        revoke_proxy_token(task_id)
        return {"status": "ok"}
    except Exception as e:
        log.warning(f"proxy-token revoke failed: {e}")
        return {"status": "error", "detail": str(e)}


_PROBE_CLAIM_GATE: dict = {}
_PROBE_CLAIM_GATE_LOCK = __import__("threading").Lock()


@router.post("/probe-jobs/claim", operation_id="runtime_probe_job_claim",
             summary="Claim one queued template probe job for this worker")
def runtime_claim_probe_job(body: dict | None = None,
                            cred: CredentialContext = Depends(_require_credential_ctx)):
    """Claim queued worker jobs (probe/health/scan/observe/cleanup/check_template/kill).

    契约（文档 §10.22/§10.23，常量唯一来源 ``src.kernel.worker_job_contract``）：
    - ``limit`` 默认 1、上限 100；``timeout_s`` 覆盖本次租约（clamp 30..3600）；
    - ``capabilities`` / ``worker_version`` 参与投递过滤：老 Worker 只拿历史类型，
      新类型（check_template/kill_sandbox）需显式声明且版本非空；
    - 响应同时给 ``job``（首个，兼容老 Worker）与 ``jobs``（全量）；
      空结果带 ``reason``（能力不匹配/暂无可取 job），不静默。
    """
    from src.domains.contracts.sandbox_control import (
        claim_sandbox_probe_job,
        has_pending_sandbox_worker_jobs,
        queued_sandbox_worker_job_types,
        sandbox_provider_ids_by_credential,
    )
    from src.kernel.worker_job_contract import claim_reason, claim_request_options
    import os
    from src.domains.contracts.sandbox_control import acquire_probe_claim_slot
    _opts = claim_request_options(body)
    if isinstance(body, dict) and any(
            key in body for key in ("capabilities", "job_types", "worker_version")):
        try:
            from src.domains.runtime.public import persist_worker_capabilities
            persist_worker_capabilities(
                int(cred.id),
                body.get("capabilities") if "capabilities" in body else body.get("job_types"),
                _opts["worker_version"])
        except Exception as _cap_e:  # noqa: BLE001 - 能力落库失败不影响 claim
            log.warning(f"probe claim: capability persist skipped "
                        f"credential={cred.id}: {_cap_e}")
    try:
        _interval = max(0.0, float(os.environ.get("PROBE_CLAIM_MIN_INTERVAL_SEC", "2") or "2"))
    except Exception:
        _interval = 2.0
    _slot = acquire_probe_claim_slot(cred.id, _interval)
    if not _slot.get("allowed"):
        # Rate limiting is normal backpressure, not an error: return an empty
        # claim so the Worker simply polls again instead of logging a failure.
        return {"job": None, "jobs": [], "rate_limited": True,
                "retry_after": int(_slot.get("retry_after") or 2)}
    provider_ids = sandbox_provider_ids_by_credential(cred.id)
    if not provider_ids:
        return {"job": None, "jobs": [], "reason": "NO_PROVIDER_BOUND"}
    # [评审 3] 空转闸：该 credential 的 Provider 上没有任何 queued/running 任务时，
    # 不必算容量快照（跨域读沙箱台账 + agent_tasks）。Worker 15s 轮询在空队列下
    # 打的正是这两张表；先问一条 LIMIT 1 再决定是否进容量判定。
    if not has_pending_sandbox_worker_jobs(provider_ids):
        return {"job": None, "jobs": [], "reason": "NO_QUEUED_JOB",
                "executor": "worker", "limit": _opts["limit"],
                "timeout_s": _opts["lease_seconds"]}
    # Second capacity gate: admin checked at enqueue, but tasks may fill the pool
    # between enqueue and claim. max=0 is fail-open, matching the claim gate.
    try:
        from src.domains.runtime.public import sandbox_provider_capacity_snapshot
        _reserve = max(0, int(os.environ.get("PROBE_CAPACITY_RESERVE", "1") or "1"))
        _snap = sandbox_provider_capacity_snapshot(provider_ids) or []
        _room = []
        for _p in _snap:
            _max = int(_p.get("max") or 0)
            _active = int(_p.get("active") or 0)
            if _max <= 0 or _active < max(1, _max - _reserve):
                _room.append(str(_p.get("provider_id") or ""))
        if _snap:
            provider_ids = [x for x in provider_ids if x in _room] or provider_ids[:0]
    except Exception as _cap_err:  # noqa: BLE001 - capacity read fail-open
        log.warning(f"probe claim capacity check skipped: {_cap_err}")
    if not provider_ids:
        return {"job": None, "jobs": [], "reason": "NO_CAPACITY"}
    worker_name = (_opts["worker_name"] or cred.owner_name or cred.owner_id
                   or f"credential-{cred.id}")
    _allowed = _opts["allowed_job_types"]
    if not _allowed:
        log.warning(f"worker claim has no permitted job_type: credential={int(cred.id)} "
                    f"reason={_opts['capability_reason'] or 'NO_CAPABLE_JOB'}")
        return {"job": None, "jobs": [], "executor": "worker",
                "reason": _opts["capability_reason"] or "NO_CAPABLE_JOB",
                "allowed_job_types": [], "limit": _opts["limit"],
                "timeout_s": _opts["lease_seconds"]}
    jobs = claim_sandbox_probe_job(
        provider_ids, worker_name=worker_name,
        worker_version=_opts["worker_version"], platforms=_opts["platforms"],
        credential_id=int(cred.id), capabilities=_opts["capabilities"],
        limit=_opts["limit"], lease_seconds=_opts["lease_seconds"])
    _reason = claim_reason(queued_sandbox_worker_job_types(provider_ids),
                           _allowed, _opts["capability_reason"]) if not jobs else ""
    _out = {"job": (jobs[0] if jobs else None), "jobs": jobs,
            "executor": "worker", "limit": _opts["limit"],
            "timeout_s": _opts["lease_seconds"],
            "allowed_job_types": _allowed}
    if _reason:
        _out["reason"] = _reason
    return _out


@router.post("/probe-jobs/{job_id}/heartbeat", operation_id="runtime_probe_job_heartbeat",
             summary="Renew a running template probe lease")
def runtime_heartbeat_probe_job(job_id: str, body: dict | None = None,
                                cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import (renew_sandbox_probe_job,
                                                       sandbox_probe_job_provider,
                                                       sandbox_provider_ids_by_credential)
    job = sandbox_probe_job_provider(job_id)
    if not job:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "probe job not found"})
    if str(job.get("provider_id") or "") not in sandbox_provider_ids_by_credential(cred.id):
        raise HTTPException(status_code=403, detail={"code": 403, "message": "provider not bound to this worker"})
    worker_name = (str((body or {}).get("worker_name") or "").strip()[:191]
                   or cred.owner_name or cred.owner_id or f"credential-{cred.id}")
    # P2-1：身份以落库 claim_credential_id 为准（旧 job 回退 claimed_by 精确匹配）。
    if not _probe_claim_identity_matches(job, cred.id, worker_name):
        log.warning(f"probe heartbeat denied reason=claim_identity_mismatch "
                    f"credential={int(cred.id)} job={job_id}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    from src.kernel.worker_job_contract import worker_claim_lease_seconds
    result = renew_sandbox_probe_job(
        job_id, worker_name=worker_name, credential_id=int(cred.id),
        lease_seconds=worker_claim_lease_seconds((body or {}).get("timeout_s")))
    if not result:
        raise HTTPException(status_code=409, detail={"code": 409, "message": "probe job is not running for this worker"})
    return result


@router.post("/probe-jobs/{job_id}/result", operation_id="runtime_probe_job_result",
             summary="Report a claimed template probe result")
def runtime_report_probe_job(job_id: str, body: dict,
                             cred: CredentialContext = Depends(_require_credential_ctx)):
    from src.domains.contracts.sandbox_control import (report_sandbox_probe_job,
                                                       sandbox_probe_job_provider,
                                                       sandbox_provider_ids_by_credential)
    job = sandbox_probe_job_provider(job_id)
    if not job:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "probe job not found"})
    allowed = sandbox_provider_ids_by_credential(cred.id)
    if str(job.get("provider_id") or "") not in allowed:
        raise HTTPException(status_code=403, detail={"code": 403, "message": "provider not bound to this worker"})
    _body = body or {}
    _engines = _body.get("engines") or []
    if not isinstance(_engines, list) or len(_engines) > 64:
        raise HTTPException(status_code=422, detail={"code": 422, "message": "invalid engines"})
    worker_name = (str(_body.get("worker_name") or "").strip()[:191]
                   or cred.owner_name or cred.owner_id or f"credential-{cred.id}")
    if not _probe_claim_identity_matches(job, cred.id, worker_name):
        log.warning(f"probe result denied reason=claim_identity_mismatch "
                    f"credential={int(cred.id)} job={job_id}")
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    try:
        result = report_sandbox_probe_job(
            job_id, worker_name=worker_name, credential_id=int(cred.id),
            status=(body or {}).get("status") or "failed",
            engines=_engines,
            error=str(_body.get("error") or "")[:512],
            result=_body.get("result") if isinstance(_body.get("result"), dict) else {})
    except PermissionError:
        # P2-1：身份不符必须是 403，不能冒泡成 500。
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "PROBE_JOB_CLAIM_MISMATCH",
            "message": "probe job is claimed by another credential"})
    if not result:
        raise HTTPException(status_code=404, detail={"code": 404, "message": "probe job not found"})
    # P2-2：终态结果落库后立刻失效进程内 job 身份缓存，避免 60s 内还能写台账。
    _terminal = str(result.get("status") or "") in ("succeeded", "failed", "cancelled")
    if not _terminal:
        try:
            _terminal = str((sandbox_probe_job_provider(job_id) or {}).get("status") or "") \
                in ("succeeded", "failed", "cancelled")
        except Exception:  # noqa: BLE001 - 回读失败不阻断结果返回
            _terminal = False
    if _terminal:
        _evict_probe_job_context(job_id)
    return result


def _sandbox_provider_owner_contexts(provider_ids) -> dict:
    """Provider ownership anchors from the mgmt domain (fail-closed -> {})."""
    _ids = [str(x) for x in (provider_ids or []) if x]
    if not _ids:
        return {}
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_owner_contexts
        return sandbox_provider_owner_contexts(_ids) or {}
    except Exception as _e:  # noqa: BLE001 - authority read failure => deny all
        log.warning(f"sandbox provider owner lookup failed: {_e}")
        return {}


def _credential_owner_contexts(cred_ids) -> dict:
    """{cred_id: {owner_name, org_id}} from the runtime-owned credential table."""
    _ids = sorted({int(x) for x in (cred_ids or []) if int(x or 0) > 0})
    if not _ids:
        return {}
    from src.kernel.bulk_read import reader
    _ph = ",".join("?" * len(_ids))
    with reader() as c:
        c.execute(f"SELECT id, owner_name, org_id FROM runtime_credentials "
                  f"WHERE id IN ({_ph})", tuple(_ids))
        _rows = c.fetchall()
    return {int(r[0]): {"owner_name": str(r[1] or ""), "org_id": str(r[2] or "")}
            for r in _rows}


def _same_credential_owner(a: dict, b: dict) -> bool:
    """同一 owner 身份（用户名 + 组织）——合法多 Worker 共用同一 Provider。"""
    if not a or not b:
        return False
    _an, _bn = str(a.get("owner_name") or ""), str(b.get("owner_name") or "")
    return bool(_an) and _an == _bn and str(a.get("org_id") or "") == str(b.get("org_id") or "")


def _provider_config_allowed(cred_id: int, caller: dict, owner: dict, primary: dict) -> bool:
    """Provider-configs 纵深：只向同一 owner 的凭据下发 Provider 配置（含明文 key）。

    - 主凭据自己：允许；
    - 同一 Provider 的其他 Worker 凭据：主凭据 owner 与调用方 owner 一致才允许
      （合法多 Worker 保持可用）；
    - legacy Provider（runtime_credential_id=0）：`updated_by` 必须等于调用方 owner；
    - 未知 owner / 读取失败：拒绝。
    """
    _rid = int((owner or {}).get("runtime_credential_id") or 0)
    if _rid and _rid == int(cred_id):
        return True
    if _rid:
        return _same_credential_owner((primary or {}).get(_rid), caller)
    _updated_by = str((owner or {}).get("updated_by") or "")
    return bool(_updated_by) and _updated_by == str((caller or {}).get("owner_name") or "")


def _provider_primary_credential(pid: str) -> dict:
    """(runtime_credential_id, updated_by) for a provider; 503 on read failure."""
    try:
        from src.domains.contracts.sandbox_control import sandbox_provider_owner_context
        return sandbox_provider_owner_context(str(pid)) or {}
    except Exception as _e:  # noqa: BLE001 - fail closed
        log.warning(f"provider ownership lookup failed provider={pid}: {_e}")
        raise HTTPException(status_code=503, detail={
            "code": 503, "error_code": "PROVIDER_OWNER_UNAVAILABLE",
            "message": "provider ownership lookup unavailable"}) from _e


def _may_rotate_provider_connection(credential_id: int, owner_ctx: dict,
                                    owner_name: str) -> bool:
    """只有 Provider 的 primary/owner 凭据能轮换 endpoint/api_key；member 一律拒绝。

    `runtime_credential_id` 是主凭据；legacy Provider 无主凭据时回退 `updated_by`
    与该上报凭据 owner 的一致性。未知 owner => False。
    """
    _rid = int((owner_ctx or {}).get("runtime_credential_id") or 0)
    if _rid:
        return _rid == int(credential_id)
    _updated_by = str((owner_ctx or {}).get("updated_by") or "")
    return bool(_updated_by) and _updated_by == str(owner_name or "")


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
    # 原 SQL 把 mgmt 的 provider 配置和本域 runtime_credentials 做跨库 LEFT JOIN。
    # 拆成：mgmt public 取 provider 行 + 本域按 cred.id 取凭据列（rc.id 恒等于该凭据 id）。
    from src.domains.contracts import sandbox_control as _mg_pv
    from src.kernel.bulk_read import reader
    _prov_rows = _mg_pv.sandbox_providers_by_credential(cred.id)
    with reader() as c:
        c.execute("SELECT name, scope, credential_uid, owner_name, org_id "
                  "FROM runtime_credentials WHERE id=?", (cred.id,))
        _rc_row = c.fetchone() or ("", "", "", "", "")
    _rc_name, _rc_scope, _rc_uid = _rc_row[0] or "", _rc_row[1] or "", _rc_row[2] or ""
    _rc_owner, _rc_org = _rc_row[3] or "", _rc_row[4] or ""
    # [P0 2026-12-19] 纵深：mapping 命中只证明“被 attach 过”，不证明同一 owner。
    # 未经 owner 授权的 attach 已在 settings 侧阻断，这里再按 provider 主凭据 owner
    # 过滤一遍，绝不把他人 Provider 的明文 api_key 下发给 member。
    _owners = _sandbox_provider_owner_contexts([p_[0] for p_ in _prov_rows])
    _primary_ctx = _credential_owner_contexts(
        [(_owners.get(str(p_[0])) or {}).get("runtime_credential_id") for p_ in _prov_rows])
    _caller_ctx = {"owner_name": _rc_owner, "org_id": _rc_org}
    rows = []
    for p_ in _prov_rows:
        _owner = _owners.get(str(p_[0])) or {}
        if not _provider_config_allowed(int(cred.id), _caller_ctx, _owner, _primary_ctx):
            log.warning(f"provider-configs denied provider={p_[0]} credential={int(cred.id)} "
                        f"reason=owner_mismatch")
            continue
        rows.append((p_[0], _rc_name, p_[1], p_[2], p_[3], p_[4], p_[5],
                     _rc_scope, _rc_uid))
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
    # 归属：grape_t_sandbox_provider_config 归 mgmt，跨域读写一律经 mgmt public
    # （sandbox_provider_owned_by / sandbox_provider_capacity_config），本文件不直查该表；
    # grape_t_cloud_sandboxes 归 runtime，读保留域解析（1146 回退 mgmt 历史落库位置）。
    from src.domains.contracts.sandbox_control import (sandbox_provider_capacity_config,
                                                       sandbox_provider_owned_by)

    if not sandbox_provider_owned_by(provider_id, cred.id):
        raise HTTPException(status_code=403,
                            detail={"code": 403, "message": "provider not bound to this credential"})
    cfg = sandbox_provider_capacity_config(provider_id)
    max_sandboxes = int(cfg.get("max") or 0)
    # [兼容回归修复 2026-12-02] task_id 为空（旧版 worker 包的预检不带
    # 自身排除参数，8070 真机实测自锁热循环 531 条消息）→ 回落「只数台账活性」旧口径：
    # 旧 worker 自己的在途认领若被计入占位，max=1 的 provider 即判满 → 预检回队 →
    # 再认领 → 热循环永不建箱（改前同任务可正常跑通，属新口径×旧包组合回归）。
    # 语义=旧 worker 预检行为不劣于改前；S-C6 同源判据不变（仍只经 runtime public）。
    # 新 worker 带 task_id 时继续用「台账活性 + 在途占位」精确口径（与认领准入闸同源）。

    # [S-C6 同判据] 流控计数**必须**与吊销门禁同源：此前这里复制了一份
    # `WHERE provider_id=? AND state IN ('creating','running')` 的 SQL，只看状态不看
    # 活性 → 僵尸行算作活跃，流控误报「资源满」而实际平台早无此箱（egress 失败/
    # worker 被杀留下的残留）。改调 runtime public 的同一活性三态判据，禁止再复制 SQL。
    active_count = 0
    inflight = 0
    try:
        from src.domains.runtime import public as _rt_active
        # D：inflight 与 active_count 必须同口径（active 恒含在途占位），
        # 无 task_id 时也计算（仅「排除自身」依赖 task_id），否则同一响应会出现
        # 「active=台账+占位」而「inflight=0」的分叉。
        _has_task_id = bool(str(task_id or "").strip())
        _excl = [task_id] if _has_task_id else []
        if _has_task_id:
            active_count = int(_rt_active.cloud_sandboxes_capacity_count(
                [provider_id], exclude_task_ids=_excl) or 0)
        else:
            # 旧 worker 包兼容（见函数头 2026-12-02 修复注）：无 task_id 时旧 worker
            # 无法自排除，若计在途占位会自锁热循环 → 回落只数台账活性。
            active_count = int(_rt_active.cloud_sandboxes_active_count(
                [provider_id]) or 0)
        inflight = int(_rt_active.cloud_sandbox_inflight_claims(
            [provider_id], exclude_task_ids=_excl) or 0)
    except Exception as _ae:  # noqa: BLE001 - 计数失败按 0 放行（不因台账不可读挡建箱）
        log.warning(f"active-sandboxes count failed for provider {provider_id}: {_ae}")
        active_count = 0
        inflight = 0
    return {"active_count": active_count, "max_sandboxes": max_sandboxes,
            # D：容量闸口径与认领准入/看板同源（配置存在、max>0 且
            # active>=max 才算满；缺行/未启用 → fail-open 恒 False）。
            "at_capacity": bool(cfg.get("configured") and cfg.get("enabled")
                                and max_sandboxes > 0 and active_count >= max_sandboxes),
            "configured": bool(cfg.get("configured")),
            "enabled": bool(cfg.get("enabled")),
            "inflight_claims": int(inflight),
            "excluded_task_id": str(task_id or ""),
            # QA 第 6 轮 M1：计数与窗口并列下发——window_sec=0 表示「拒绝窗口未
            # 配置（env 未设）」，此时 recent 恒 0 不得解读为「无容量拒绝」。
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
    """[沙箱迁移] 查询沙箱开关配置（全局 + 引擎维度，2e13b015d）。

    The route stays on the public contract (dependency chain unchanged); admin
    authorization is enforced inside so the label matches the permission.
    """
    if not _is_platform_admin_user(user):
        raise HTTPException(status_code=403, detail={
            "code": 403, "error_code": "ADMIN_ONLY",
            "message": "admin only"})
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
    # [引擎探测 spec] 每模板预装引擎探测结果（worker 建箱实测）：
    # → binding UPSERT status='detected'（enabled=1 直接参与调度；manual 恒赢不降级）
    templates: list = []
    template_engines: list = []


@router.post("/sandbox-provider-report", operation_id="runtime_sandbox_provider_report",
             summary="Sandbox worker reports platform info (endpoint/SSL/templates)")
@audited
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

    # 凭据归属（生成沙箱凭据的用户）——本函数下游只消费 owner_name
    # （UPSERT owner 名 + 完成日志）；D105 前「owner_name → 数字 user_id 对齐」
    # 链（active_account_id_by_username + gitcode 映射兜底）计算出的
    # _owner_id/_scope/_repo_key 从未被读——曾是 int() 旧口径崩溃点（uuid 主键下
    # 每次上报都 ValueError 刷 "credential lookup failed"），随死代码一并删除。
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
        # UPSERT：按凭据精确命中（一凭据一 Provider）。[key 机制废弃 2026-10-29]
        # 原 cred_id=0 兜底分支（cloud-local.key 时代无凭据上报）删除——端点本身
        # 已 _require_credential（必须 rta_），credential_id 恒>0，兜底为死代码；
        # Provider 只能由「生成沙箱凭据」诞生，生命周期=凭据生命周期。
        from src.domains.contracts import sandbox_control as _mg_pc
        row = _mg_pc.sandbox_provider_by_credential(credential_id) or None
        if row:
            pid, _old_key, _old_extra = row[0], row[1], (row[2] or "")
            # [P0 2026-12-19] 只有 Provider primary/owner 凭据可轮换 endpoint/api_key；
            # member 只能做模板补报，不能改他人平台连接（否则可劫持后续调度去向）。
            _owner_ctx = _provider_primary_credential(pid)
            _rotate = bool(endpoint or body.api_key)
            if _rotate and not _may_rotate_provider_connection(
                    int(credential_id), _owner_ctx, _owner_name):
                log.warning(f"sandbox provider report denied: credential={int(credential_id)} "
                            f"provider={pid} reason=member_cannot_rotate")
                raise HTTPException(status_code=403, detail={
                    "code": 403, "error_code": "PROVIDER_PRIMARY_ONLY",
                    "message": "only the provider primary credential may update endpoint/api_key"})
            _new_key = _enc(body.api_key) if body.api_key else _old_key
            # extra 合并：保留 DB 已有非空项（proxy_node_ip 等），证书覆盖
            try:
                _merged = json.loads(_old_extra) if _old_extra else {}
            except Exception:
                _merged = {}
            _merged.update(_extra)
            # [endpoint 直接入库] 空值不覆盖——endpoint/api_key 权威源在库（生成时入库/
            # 页面编辑），worker 上报已降级为模板补报（不带 endpoint/api_key）
            # 表归 mgmt：SQL 在 mgmt public 一份
            from src.domains.contracts import sandbox_control as _mg_pub
            _old_ep = _mg_pub.sandbox_provider_endpoint(pid)
            _mg_pub.update_sandbox_provider(
                pid, (endpoint or _old_ep), _new_key,
                json.dumps(_merged, ensure_ascii=False), _owner_name or "sandbox-worker")
        else:
            from src.kernel.sandbox_uid import new_row_uid as _nru_pc
            pid = _nru_pc()
            # 表归 mgmt：INSERT 走 mgmt public（INSERT 不带 scope/user_id/repo_key，范围由凭据承担）
            from src.domains.contracts import sandbox_control as _mg_pub_ins
            _mg_pub_ins.insert_sandbox_provider(
                pid, platform, endpoint, _enc(body.api_key) if body.api_key else "",
                _extra_json, 1, 10, _owner_name or "sandbox-worker", credential_id)
        # Scope 决定初始化语义：global 由 Admin 治理；user/repo 由用户自助开通。
        _cred_scope = ""
        try:
            from src.domains.runtime.public import credential_scope_owner
            _scope_info = credential_scope_owner(int(credential_id))
            _cred_scope = str((_scope_info or ("", ""))[0] or "").lower()
        except Exception:
            _cred_scope = ""
        from src.domains.mgmt.public import template_policy_for_scope
        _tpl_policy = template_policy_for_scope(_cred_scope)
        _user_provisioning = _tpl_policy.auto_probe
        _tpl_upserted = 0
        _tpl_added = 0
        _tpl_updated = 0
        _now_tpl = datetime.now(timezone.utc).isoformat()
        _eng_map: dict = {}
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            _te_tid = str(te.get("template_id") or "").strip()
            if not _te_tid:
                continue
            _names = []
            for eng in (te.get("engines") or []):
                if isinstance(eng, dict):
                    _en = str(eng.get("engine") or "").strip()
                    if _en:
                        _names.append(_en)
            _eng_map[_te_tid] = _names
        for t in (body.templates or []):
            if not isinstance(t, dict):
                continue
            _tid = (t.get("template_id") or "").strip()
            if not _tid:
                continue
            _tst = str(t.get("status") or "ready").lower()
            if _tst not in ("ready", "ok"):
                continue
            from src.domains.mgmt import public as _mg_pub_tpl
            _exists = _mg_pub_tpl.sandbox_template_id(pid, _tid)
            if not _exists:
                from src.kernel.sandbox_uid import new_row_uid as _nru_tp
                _mg_pub_tpl.insert_sandbox_template(
                    _nru_tp(), t.get("alias") or _tid, pid, _tid,
                    t.get("alias") or "", t.get("description") or "",
                    _tpl_policy.initial_enabled,
                    _owner_name or "sandbox-worker", _now_tpl,
                    review_status=_tpl_policy.initial_review_status,
                    source_status="ready")
                _tpl_added += 1
            else:
                _tpl_updated += 1
            _probe_done = _tid in _eng_map
            _mg_pub_tpl.update_sandbox_template_scan(
                pid, _tid, name=t.get("alias") or "",
                description=t.get("description") or "", now=_now_tpl,
                probe_done=_probe_done, probe_ok=bool(_eng_map.get(_tid)),
                engines=_eng_map.get(_tid) or [])
            _tpl_upserted += 1
        # Probe evidence is engine/provider-scoped. A user provider may not
        # have a template row for every scanned template yet, but a successful
        # build+--version still proves the engine can run; record it on the
        # runtime independently of template binding so claim does not stay
        # ``probe_status=pending``.
        _now_iso = datetime.now(timezone.utc).isoformat()
        _probe_engines_seen: set[str] = set()
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            for eng in (te.get("engines") or []):
                if isinstance(eng, dict):
                    _et_seen = (eng.get("engine") or "").strip()
                    if _et_seen:
                        _probe_engines_seen.add(_et_seen)
        if _probe_engines_seen:
            _ph = ",".join(["?"] * len(_probe_engines_seen))
            c.execute(
                f"UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                f"probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                f"WHERE runtime_type='cloud' AND provider_id=? "
                f"AND engine_type IN ({_ph})",
                (_now_iso, str(pid), *sorted(_probe_engines_seen)))
        # [引擎探测 spec] 模板引擎探测结果 → binding UPSERT（detected 语义）
        # manual 恒赢：已有 manual binding 的 (provider_id, engine_type) 不降级不改写；
        # detected 直接 enabled=1 参与调度（用户裁定 2026-11-02：无需前端勾选）。
        # 引擎类型校验 = ENGINE_REGISTRY（白名单边界与探测侧一致）。
        _engines_bound = 0
        if _user_provisioning:
            # User provisioning probe results are enough to make the newly
            # registered runtime claimable. Template binding can lag when the
            # user provider has no local template row yet; do not leave the
            # runtime stuck at probe_status=pending.
            c.execute(
                "UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                "probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                "WHERE runtime_type='cloud' AND credential_id=?",
                (_now_iso, int(credential_id)))
        for te in (body.template_engines or []):
            if not isinstance(te, dict):
                continue
            _te_tid = (te.get("template_id") or "").strip()
            if not _te_tid:
                continue
            # 模板 db id（binding 关联的是 grape_t_sandbox_templates.id 不是平台 hash）
            # [F14 禁用传导 2026-11-13] 一并取 enabled——模板禁用（settings toggle）后，
            # 引擎不注册/绑定不回 detected、存量引擎行下线。此前 toggle 只改
            # grape_t_sandbox_templates.enabled，注册链路不读它 → 禁用 75s+ 引擎仍 online
            # （E2E 实证），「绑定引擎将下线」承诺无兑现端（凭据卡/引擎卡不同步根因）。
            from src.domains.mgmt import public as _mg_pub_te
            _tr = _mg_pub_te.sandbox_template_row(pid, _te_tid)
            if not _tr:
                continue
            _tpl_db_id = _tr[0]
            _tpl_enabled = bool(_tr[1])
            if not _tpl_enabled:
                # 禁用模板：binding 降级 disabled + 该模板云引擎行下线（幂等，摘除即终态）
                # [1292 修复 2026-11-14] agent_runtimes.provider_id/template_id 与
                # grape_t_engine_template_binding 的写侧均为字符串锚（注册链 UPDATE ... SET
                # provider_id=? 传 str，见 :531）；读侧比较必须同为字符串——传 int 参数
                # 会触发 MariaDB 把 TEXT 列 cast 成 DECIMAL，存量 '' 行即 1292
                # "Truncated incorrect DECIMAL value: ''"（M1 E2E 实测：worker 探测批
                # provider-report 500，cloud 引擎注册链整链阻断）。binding 表列型为
                # int 时字符串比较 MariaDB 仍数值兼容，不受影响。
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
                # （manual 语义按引擎级——手工绑过的引擎整体不被探测改写）
                    continue
                from src.domains.mgmt import public as _mg_pub_mh
                _manual_hits = _mg_pub_mh.count_manual_sandbox_bindings(pid, _et)
                if _manual_hits:
                    continue
                # [多模板共用引擎修复 2026-11-04] UPSERT 按 (provider, engine, template)
                # 三元组——UNIQUE 约束本就允许同引擎绑多模板（多模板共用引擎迁移语义，
                # db_setup 5383 起），此前实现退化成按 (provider, engine) 单行改写：
                # 上报 [tpl-A: hermes, tpl-B: hermes, ...] 时循环内每条 UPDATE 同一行，
                # 最后遍历的模板胜出，其余模板引擎列恒空（实测 s1/sg：4 模板同装
                # hermes 只落 1 行 binding）。manual 路径（bind-engine API）本就按
                # 三元组，仅探测上报这条窄了。
                from src.domains.mgmt import public as _mg_pub_up
                _mg_pub_up.upsert_sandbox_template_binding(
                    pid, _et, _tpl_db_id, (eng.get("version") or "")[:64], _now_iso)
                _engines_bound += 1
                # 模板探测成功（建箱 + 引擎 --version）是云端沙箱引擎的
                # 可执行证据——写入对应 cloud runtime 的 probe 证据，health_scorer
                # 据此在平台恢复后 10 分钟窗口内消除 consecutive_failures（仅靠心跳
                # 不能证明沙箱能建能跑）。
                # 复审（Optional）：这里**只写 probe 证据**，不动 `healthy`。
                # 无条件 `healthy=1` 会把注册链按 `llm_provider_ok=0` / backend 不可用
                # 置下的 `healthy=0`（见同文件注册侧 apply_registration_state /
                # backend_health.observe_capability）覆盖回来，把本该排除的引擎重新
                # 放回调度池——healthy 的判定口径归既有 probe/capability 链路所有。
                try:
                    # ``agent_runtimes.template_id`` may hold either the template
                    # database id or the platform template ref, depending on the
                    # registration payload. Match both so user-scoped workers get
                    # their probe evidence written instead of staying ``pending``.
                    c.execute(
                        "UPDATE agent_runtimes SET probe_status='ok', probe_last=?, "
                        "probe_ok_streak=COALESCE(probe_ok_streak,0)+1 "
                        "WHERE runtime_type='cloud' AND provider_id=? "
                        "AND (template_id=? OR template_id=?) AND engine_type=?",
                        (_now_iso, str(pid), str(_tpl_db_id), str(_te_tid), _et))
                except Exception as _pe:
                    log.debug(f"sandbox provider report probe evidence update failed: {_pe}")
        db.commit()
    log.info(f"sandbox provider report: cred={credential_id} platform={platform} provider_id={pid} "
             f"templates={_tpl_upserted} engines_detected={_engines_bound} owner={_owner_name}")
    # scan 计数口径（文档 §10.22.6）：Worker scan 回填真实 added/updated，
    # disabled 由 mgmt 侧 reconcile_sandbox_scan_result 在 job 终态时计算。
    return {"provider_id": pid, "templates_upserted": _tpl_upserted,
            "added": _tpl_added, "updated": _tpl_updated, "disabled": 0,
            "engines_detected": _engines_bound, "status": "ok",
            "auto_probe": bool(_tpl_policy.auto_probe)}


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
@audited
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
@audited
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

# 逐 (repo, PR) 审查锚点读写（GET / PUT /api/runtime/pr-review-anchor）。
# 并入 runtime.router，使 main/worker 进程与合并契约同时获得该端点，无需各处重复挂载。
from src.domains.runtime.routes import pr_review_anchor as _pr_review_anchor_routes  # noqa: E402

router.include_router(_pr_review_anchor_routes.router)
