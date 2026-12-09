"""Issue #4443：池内无可认领引擎 → 派发前置闸门 + 排队龄期收敛。

事故形状（生产实测 2026-11-26 00:16–03:10 CST）：`grape_prod_runtime.agent_tasks` 中 6 个
`agent_type=sre / pool_tag=sre` 任务创建后**从未被认领**（`runtime_id=0`、`started_at=NULL`），
滞留 1h35m–2h53m；同一时刻全库 215 个 `healthy=1 AND status='online'` 引擎，但带 `sre` 能力的
仅 1 台且 `scope=repo owner_id=gitcode:hwScilab/sci-space`（不覆盖 `Lingxi-HandsOn/gallery`）、
无 `scope=global` 引擎 —— 数学上没有可认领方，而日志面**零** ERROR/WARNING：
`claim_by_tag()` 在候选为空时静默 `return None`，任务既不 failed 也不 cancelled。

本模块提供三件事（均可 env 关闭/调参，无 DDL）：

1. `probe_claim_candidates()`：把「标签匹配 ∧ scope 覆盖」后的候选分成
   *结构性空*（`no_tag_capability` / `no_scope_coverage`）与 *瞬态空*
   （有可覆盖引擎但离线/满载/低健康分——探测不看健康态，交给龄期扫描）；
2. `apply_structural_gate()`：结构性空 → 任务立即 `failed` + 结构化 `result_text`
   + 关联事件终态，替代「无限 queued」；
3. `sweep_queue_starved_once()`：`queued ∧ runtime_id=0` 龄期扫描——软阈值（默认 900s）
   一条 WARN + 指标 `grape_task_queue_starved_total{pool_tag,repo_key}` +1（**只告警一次**，
   标记持久化在 `agent_tasks.errors`，跨扫描周期/进程重启仍生效），硬阈值（默认 1800s，
   Issue #6146 起必须小于 autopilot 轮询超时 5400s）自动 `cancelled` 并落可追溯原因。

设计依据：`docs/issue-4443/spec.md` / `docs/issue-4443/plan.md`。
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.user_ids import has_user_id, norm_uid

# 结构性空集的两种原因码（落 result_text，供 SQL/日志检索）
REASON_NO_TAG_CAPABILITY = "no_tag_capability"
REASON_NO_SCOPE_COVERAGE = "no_scope_coverage"
# Issue #5935：有 tag、有 scope 覆盖，但候选引擎全部关闭广播（**非结构性**，可运维恢复）
REASON_NO_BROADCAST_CANDIDATE = "no_broadcast_candidate"
# 软阈值告警 / 硬阈值取消的原因码
REASON_WAIT_WARN = "queue_wait_warn"
REASON_WAIT_TIMEOUT = "queue_wait_timeout"

# 软阈值：超龄只告警（一条 WARN + 指标 +1），不改变任务状态。
DEFAULT_WARN_SECONDS = 900
# Issue #6146 阈值分层：排队硬阈值必须**先于** autopilot 轮询超时（5400s）收口，
# 否则「排队饿死」会被轮询抢跑并误报为 worker 执行超时。默认软 900s / 硬 1800s；
# env 可各自覆盖（硬不得小于软）。
DEFAULT_CANCEL_SECONDS = 1800
# 扫描下限：刚入队的任务不参与龄期扫描（引擎注册/心跳有秒级延迟，立即判死会误杀
# 正常派发；结构性空在入队闸门已经处理过，这里只兜底「入队时还是瞬态」的任务）。
DEFAULT_MIN_AGE_SECONDS = 120

# 「已告警」持久化标记（写在 agent_tasks.errors 文本尾部；不新增列、不做 DDL）。
_WARN_MARKER = "queue_starved_warn_at="

# 结构性空集只含「数学上无候选」两类；Issue #5935 的 no_broadcast_candidate 属可运维恢复项
# （打开广播开关或改绑即可），**不得**纳入——入队闸门立即判死会把「刚关开关等运维打开」误杀。
_STRUCTURAL_REASONS = (REASON_NO_TAG_CAPABILITY, REASON_NO_SCOPE_COVERAGE)


def _env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = int(float(raw))
    except Exception:
        return default
    return v if v > 0 else default


def gate_enabled() -> bool:
    """派发前置闸门开关（默认开）。"""
    return _env_flag("QUEUE_STARVED_GATE", True)


def sweep_enabled() -> bool:
    """排队龄期扫描开关（默认开）。"""
    return _env_flag("QUEUE_STARVED_SWEEP", True)


def thresholds() -> tuple[int, int, int]:
    """(软阈值秒, 硬阈值秒, 扫描下限秒)。硬阈值不低于软阈值。"""
    warn = _env_int("QUEUE_STARVED_WARN_SECONDS", DEFAULT_WARN_SECONDS)
    cancel = _env_int("QUEUE_STARVED_CANCEL_SECONDS", DEFAULT_CANCEL_SECONDS)
    if cancel < warn:
        cancel = warn
    return warn, cancel, _env_int("QUEUE_STARVED_MIN_AGE_SECONDS", DEFAULT_MIN_AGE_SECONDS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CandidateProbe:
    """候选探测结果（纯数据，无副作用）。

    - `total_runtimes`：全库已注册引擎数（0 = 注册表冷启动，任何池都无候选，属瞬态）；
    - `tag_engines`：具备该 tag（精确 / `all` 通配）且 `enabled=1` 的引擎数（诊断全集，含广播关闭）；
    - `scope_engines`：其中 scope/owner 覆盖本任务**且参与广播**的引擎数（= candidate_count，
      结构层，不看健康态；Issue #5935 起不再计入 broadcast_enabled=0 的引擎）；
    - `broadcast_off_engines`：tag 能力 ∧ scope 覆盖 ∧ 广播关闭的引擎数（Issue #5935）；
    - `reason_code`：`""` = 有候选或不可判定；否则为「无候选」原因码。
    """

    pool_tag: str
    repo_key: str = ""
    total_runtimes: int = 0
    tag_engines: int = 0
    scope_engines: int = 0
    broadcast_off_engines: int = 0
    reason_code: str = ""

    @property
    def structural(self) -> bool:
        """结构性空集（无人可认领，等多久都不会被认领）。"""
        return self.reason_code in _STRUCTURAL_REASONS

    def as_dict(self) -> dict:
        return {
            "pool_tag": self.pool_tag,
            "repo_key": self.repo_key,
            "total_runtimes": self.total_runtimes,
            "tag_engines": self.tag_engines,
            "scope_engines": self.scope_engines,
            "broadcast_off_engines": self.broadcast_off_engines,
            "reason_code": self.reason_code,
        }


def _safe_uid(value) -> tuple[int, str]:
    """user_id 安全整型化：返回 `(数值, 原始串)`，非法形态绝不抛异常（Issue #6147）。

    D105 后 `grape_accounts.id` 是 UUID 字符串，`int(uuid)` 会抛 `ValueError` 并被各层
    `except` 静默吞掉，导致 #4443 防饿死闸门/龄期扫描整体失效。这里：纯数字 → 数值 +
    原串；UUID/其它 → 数值 0 + 原串（供 `scope=user` 字符串匹配，不丢弃原始身份）。
    """
    raw = str(value if value is not None else "").strip()
    try:
        return int(raw), raw
    except (TypeError, ValueError):
        return 0, raw


def _scope_covers(scope, owner_id, owner_name, repo_key: str, user_id,
                  uid_resolver=None) -> bool:
    """引擎 scope/owner 是否覆盖该任务的仓库/用户（口径对齐 `claim_by_tag`）。

    `claim_by_tag` 用 `LEFT JOIN runtime_credentials` 取 scope：凭据行缺失或 scope 为空
    → 按 `global` 放行；`repo` 比对 owner（去平台前缀），`user` 比对 owner_name → uid。
    `uid_resolver(owner_name)` 由调用方注入（一次探测内缓存，避免逐引擎重复查库）。

    Issue #6147：`user_id` 可能是 UUID 字符串（D105），`scope=user` 先按原始串相等匹配，
    再按安全整型后的数值比较；禁止裸 `int()` 抛 `ValueError`。
    """
    scope = (scope or "global").strip().lower()
    owner_id = (owner_id or "").strip()
    owner_name = (owner_name or "").strip()
    if scope == "repo":
        if not owner_id:
            return False  # repo 作用域但无 owner → 认领 SQL 只会匹配空 repo_key
        from src.kernel.repo_key import from_repo_key
        _owner_norm = (from_repo_key(owner_id) or "").strip().lower()
        _repo_norm = (from_repo_key(repo_key or "") or "").strip().lower()
        return bool(_owner_norm) and _owner_norm == _repo_norm
    if scope == "user":
        if not owner_name or not has_user_id(user_id):
            return False
        if uid_resolver is None:
            return False
        _uid_value, _uid_raw = _safe_uid(uid_resolver(owner_name))
        _task_value, _task_raw = _safe_uid(user_id)
        # 字符串路径优先（UUID 字符串只在这一路可比），数值路径兜底 int/数字串混用。
        if _task_raw and _uid_raw and _task_raw == _uid_raw:
            return True
        return bool(_task_value) and bool(_uid_value) and _task_value == _uid_value
    # global（含未知 scope）→ 可认领所有仓库
    return True


def probe_claim_candidates(cursor, *, pool_tag: str, repo_key: str = "",
                           user_id: int | str = 0) -> CandidateProbe:
    """探测该 `pool_tag` 池对当前任务是否存在可认领候选（纯读，不改 DB）。

    三态判定（与 `claim_by_tag` 同一把尺子：tag ∧ scope）：
    - 注册表 0 行 → 冷启动，不判定（瞬态）；
    - 无任何引擎具备该 tag → `no_tag_capability`；
    - 具备该 tag 的引擎无一 scope 覆盖本任务 → `no_scope_coverage`；
    - 有覆盖引擎 → `reason_code=""`（是否在线/满载由龄期扫描与认领侧处理）。

    性能：tag ∧ scope 用**一条** JOIN 查询取回，scope 比对在内存完成——单次探测固定 2 条
    COUNT + 1 条 JOIN，不随引擎数展开 N 次查询（生产池内可达数百台）。
    """
    tag = (pool_tag or "").strip().lower()
    if not tag:
        return CandidateProbe(pool_tag="", repo_key=repo_key or "")
    try:
        row = cursor.execute("SELECT COUNT(*) FROM agent_runtimes").fetchone()
        total = int(row[0] or 0) if row else 0
    except Exception as e:  # noqa: BLE001
        log.warning(f"queue_starve: runtime count probe failed: {e}")
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "")
    if total <= 0:
        # 注册表冷启动（新环境/引擎未注册）：此时任何池都无候选，判死会误杀首批任务。
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=0)
    # 能力数据面未就绪（engine_capabilities 全表无 enabled 行）：历史引擎可能只登记了
    # role_tags 而能力表尚未回填 —— 缺行不代表「结构性无能力」，按瞬态处理（不判死）。
    try:
        _cap_cnt = cursor.execute(
            "SELECT COUNT(*) FROM engine_capabilities WHERE enabled=1").fetchone()
        if int((_cap_cnt[0] if _cap_cnt else 0) or 0) <= 0:
            log.debug("queue_starve: capability table empty, treat as transient "
                      f"(tag={tag} repo={repo_key or '-'})")
            return CandidateProbe(pool_tag=tag, repo_key=repo_key or "",
                                  total_runtimes=total)
    except Exception as e:  # noqa: BLE001
        log.warning(f"queue_starve: capability count probe failed: {e}")
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=total)
    _sel_cols = "ec.runtime_id, rc.scope, rc.owner_id, rc.owner_name"
    _from_sql = (
        "FROM engine_capabilities ec "
        "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ec.enabled=1 AND (ec.tag=? OR ec.tag='all')")
    # Issue #5935：候选与「广播关闭」分两条 SQL 取，口径与认领侧
    # `service._runtime_broadcast_enabled` / `service._broadcast_enabled_value` 同尺：
    # 缺列 NULL **与**空串都按 1（参与广播）——`NULLIF` 对齐 Python 侧的空串 fail-open，
    # 防止 probe 候选数与认领/归因侧背离（#1487 单尺教训）。tag_engines 仍是全集
    # （两条并集），scope_engines 只数广播开启的。
    _sql_on = (f"SELECT DISTINCT {_sel_cols} {_from_sql} "
               "AND COALESCE(NULLIF(ar.broadcast_enabled, ''), 1) = 1")
    _sql_off = (f"SELECT DISTINCT {_sel_cols} {_from_sql} "
                "AND COALESCE(NULLIF(ar.broadcast_enabled, ''), 1) = 0")
    try:
        _rows_on = cursor.execute(_sql_on, (tag,)).fetchall()
        _rows_off = cursor.execute(_sql_off, (tag,)).fetchall()
    except Exception as e:  # noqa: BLE001
        # 旧 schema 缺 broadcast_enabled 列 → fail-open：回退到不含广播维度的 SQL，
        # 不清空候选、不判死（WARNING 一次即可）。
        log.warning(f"queue_starve: broadcast probe unavailable, fail-open "
                    f"(schema missing broadcast_enabled?) tag={tag}: {e}")
        try:
            _rows_on = cursor.execute(
                f"SELECT DISTINCT {_sel_cols} {_from_sql}", (tag,)).fetchall()
        except Exception as e2:  # noqa: BLE001
            log.warning(f"queue_starve: capability probe failed for tag={tag}: {e2}")
            return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=total)
        _rows_off = []
    _cap_rows = [r for r in (_rows_on or []) if r and r[0] is not None]
    _off_rows = [r for r in (_rows_off or []) if r and r[0] is not None]
    if not _cap_rows and not _off_rows:
        return CandidateProbe(pool_tag=tag, repo_key=repo_key or "", total_runtimes=total,
                              reason_code=REASON_NO_TAG_CAPABILITY)
    _uid_cache: dict = {}

    def _uid_of(owner_name: str) -> int | str:
        if owner_name in _uid_cache:
            return _uid_cache[owner_name]
        _v: int | str = 0
        try:
            from src.domains.mgmt import public as _mgmt_public
            # Issue #6147：D105 后账号 id 是 UUID 字符串，用 norm_uid 归一（禁裸 int()）。
            _v = norm_uid(_mgmt_public.account_id_by_username_valid_any(
                owner_name, cursor=cursor))
        except Exception as e:  # noqa: BLE001
            log.debug(f"queue_starve: user scope resolve failed for {owner_name}: {e}")
            _v = 0
        _uid_cache[owner_name] = _v
        return _v

    _tag_ids = {int(r[0]) for r in _cap_rows} | {int(r[0]) for r in _off_rows}
    covering = sum(
        1 for r in _cap_rows
        if _scope_covers(r[1], r[2], r[3], repo_key or "", user_id or 0, _uid_of))
    broadcast_off = sum(
        1 for r in _off_rows
        if _scope_covers(r[1], r[2], r[3], repo_key or "", user_id or 0, _uid_of))
    if covering:
        _reason = ""
    elif broadcast_off:
        # 可运维恢复项：不入 _STRUCTURAL_REASONS（入队闸门不得立即判死）。
        _reason = REASON_NO_BROADCAST_CANDIDATE
    else:
        _reason = REASON_NO_SCOPE_COVERAGE
    return CandidateProbe(
        pool_tag=tag, repo_key=repo_key or "", total_runtimes=total,
        tag_engines=len(_tag_ids), scope_engines=covering,
        broadcast_off_engines=broadcast_off, reason_code=_reason,
    )


def _detail_kv(probe: CandidateProbe, waited_seconds: float, reason_code: str = "") -> str:
    """`key=value` 键值对（可直接 SQL/日志检索）。"""
    return (f"repo_key={probe.repo_key or '-'} pool_tag={probe.pool_tag or '-'} "
            f"candidate_count={probe.scope_engines} tag_engines={probe.tag_engines} "
            f"broadcast_off_engines={probe.broadcast_off_engines} "
            f"waited_seconds={int(max(0.0, float(waited_seconds or 0.0)))} "
            f"reason_code={reason_code or probe.reason_code or '-'}")


def reason_text(probe: CandidateProbe, waited_seconds: float = 0.0,
                reason_code: str = "") -> str:
    """结构性空集的结构化原因文案（人话 + key=value 详情）。"""
    _code = reason_code or probe.reason_code
    if _code == REASON_NO_TAG_CAPABILITY:
        human = (f"派发前置校验失败：全库 {probe.total_runtimes} 个已注册引擎中，"
                 f"没有任何一个启用中的引擎具备标签 {probe.pool_tag}（也无 'all' 通配引擎）——"
                 f"该池在数学上无候选，任务停止派发。请补齐该标签的引擎能力，或调整场景节点。")
    elif _code == REASON_NO_SCOPE_COVERAGE:
        human = (f"派发前置校验失败：具备标签 {probe.pool_tag} 的 {probe.tag_engines} 个引擎中，"
                 f"没有一条的 scope/owner 覆盖本任务仓库 {probe.repo_key or '-'}——"
                 f"该池对本仓库无候选，任务停止派发。请把引擎 scope 配置为 global，"
                 f"或绑定覆盖该仓库的引擎。")
    elif _code == REASON_NO_BROADCAST_CANDIDATE:
        human = (f"派发前置校验失败：具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 "
                 f"{probe.repo_key or '-'} 的 {probe.broadcast_off_engines} 台引擎均已关闭广播"
                 f"（broadcast_enabled=0），不参与池认领——请打开这些引擎的广播开关，"
                 f"或改绑参与广播的引擎。")
    else:
        human = "派发前置校验失败：池内无可认领引擎，任务停止派发。"
    return f"{human}（{_detail_kv(probe, waited_seconds, _code)}，Issue #4443）"


def timeout_text(probe: CandidateProbe, waited_seconds: float, cancel_seconds: int) -> str:
    """硬阈值自动取消的原因文案（有可覆盖引擎但迟迟未被认领 → 瞬态/容量侧问题）。

    Issue #5935：``no_broadcast_candidate`` 的 ``scope_engines`` 已排除广播关闭引擎，
    不能再套「池内存在 scope 覆盖的引擎（N 台）」——否则 0 台与文案自相矛盾；走广播
    关闭专属文案，指向开关/改绑的运维动作。
    """
    _waited = int(max(0.0, float(waited_seconds or 0.0)))
    _cancel = int(cancel_seconds)
    if probe.reason_code == REASON_NO_BROADCAST_CANDIDATE:
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s 仍无引擎认领，任务已自动取消："
                 f"具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 {probe.repo_key or '-'} 的 "
                 f"{probe.broadcast_off_engines} 台引擎均已关闭广播（broadcast_enabled=0），"
                 f"不参与池认领——请打开这些引擎的广播开关，或改绑参与广播的引擎。")
    else:
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s "
                 f"仍无引擎认领，任务已自动取消：池内存在 scope 覆盖的引擎（{probe.scope_engines} 台），"
                 f"但都没有认领——请检查引擎在线/满载/健康分与后端冷却状态。")
    return f"{human}（{_detail_kv(probe, waited_seconds, REASON_WAIT_TIMEOUT)}，Issue #4443）"


def should_gate(*, runtime_id: int, pool_tag: str = "", pool_agent_type: str = "") -> bool:
    """是否适用派发前置闸门：只针对**池任务**（runtime_id=0 + 路由标签非空）。

    显式定向（runtime_id>0）任务的派发由 #253「绑定引擎全不可达」语义负责；
    标签为空的直连任务不经池路由，同样不判定。
    """
    if not gate_enabled():
        return False
    if int(runtime_id or 0) != 0:
        return False
    return bool((pool_tag or pool_agent_type or "").strip())


def apply_structural_gate(cursor, *, task_id: str, probe: CandidateProbe,
                          waited_seconds: float = 0.0, commit=None) -> bool:
    """结构性空候选 → 任务立即 `failed`（幂等，仅动 `status='queued'`）。

    Lock contract：调用方必须已持有 `db_lock` 并传入该临界区的 cursor
    （与 `_fail_task_pool_unreachable` 同约定），本函数不重复取锁。

    ``commit``：提交回调，由调用方注入其**游标所属连接**的提交方式
    （enqueue 传 `_rt_db.commit`，own-DSN sweeper 传 `cleanup._commit`）。
    缺省时按游标自身连接提交，绝不无条件提交 mgmt/主库连接（QA 复审 Required 1）。
    """
    if not probe.structural or not task_id:
        return False
    return converge_queued_task(
        cursor, task_id=task_id, final_status="failed",
        text=reason_text(probe, waited_seconds=waited_seconds),
        log_scope="queue_starved_gate",
        diag=f"queue_starved_{probe.reason_code}={_now_iso()}",
        commit=commit,
    )


_MAX_ERRORS_TEXT = 8000
_MAX_DIAG_NOTE = 2000


def _bounded_json_list(items: list) -> str:
    """序列化 JSON list，超限时按条目丢弃最早项（绝不从 JSON 中间截断）。

    Issue #6146 QA P3：直接 `json.dumps(...)[:_MAX_ERRORS_TEXT]` 会把 JSON 截成
    半截文档，UI 归因摘要无法解析。这里保留最新尾段，且每次丢弃后重新序列化，
    保证输出始终是合法 JSON list。
    """
    while items:
        _out = json.dumps(items, ensure_ascii=False)
        if len(_out) <= _MAX_ERRORS_TEXT:
            return _out
        items.pop(0)
    return "[]"


def _append_diag(errors_text: str, diag: str) -> str:
    """把一行诊断追加进 `agent_tasks.errors`，保持既有 JSON 列表形态不被破坏。

    `errors` 既是诊断通道也是失败原因来源（`strip_task_diagnostics` / `summarize_task_errors`
    按 JSON 列表解析）。入队时该列通常是 `[{"diagnostic": true, ...}]`（#2790 token 诊断），
    因此这里：JSON list → 追加 `{"diagnostic": true, "note": ...}` 保持可解析；历史纯文本 →
    追加一行。空值也写成 JSON list，避免告警标记被 `summarize_task_errors` 当失败原因展示。

    文本有界（8000 上限）：**先按条目/note 截断再序列化**，绝不从序列化结果中间截断
    （QA 复审 Optional：截断会破坏 JSON 结构，UI 归因摘要无法解析）。
    """
    if not diag:
        return errors_text or ""
    _raw = errors_text or ""
    if not _raw.strip():
        return json.dumps([{"diagnostic": True, "note": str(diag)[:_MAX_DIAG_NOTE]}],
                          ensure_ascii=False)[:_MAX_ERRORS_TEXT]
    try:
        _parsed = json.loads(_raw)
    except Exception:  # noqa: BLE001
        _parsed = None
    if isinstance(_parsed, list):
        _parsed.append({"diagnostic": True, "note": str(diag)[:_MAX_DIAG_NOTE]})
        # 超限时丢弃最早条目，保证仍是合法 JSON list。
        _out = _bounded_json_list(_parsed)
        if _out != "[]":
            return _out
        return json.dumps([{"diagnostic": True, "note": str(diag)[:_MAX_DIAG_NOTE]}],
                          ensure_ascii=False)
    _diag = str(diag)[:_MAX_DIAG_NOTE]
    # 非 JSON 历史纯文本：保留最新尾段（含本次 diag/marker）。旧实现的头截断在头部
    # 占满 8000 时会丢弃刚追加的 marker，导致宽限反复授予、永不判死（Issue #5360）。
    return f"{_raw}\n{_diag}"[-_MAX_ERRORS_TEXT:]


def append_diag(errors_text: str, diag: str) -> str:
    """跨模块追加诊断行（Issue #5360 对外公开入口，语义同 _append_diag）。"""
    return _append_diag(errors_text, diag)


def converge_queued_task(cursor, *, task_id: str, final_status: str, text: str,
                         log_scope: str, diag: str = "", error_code: str = "",
                         commit=None) -> bool:
    """把 `queued` 任务收敛到终态 + 回写关联事件（幂等：仅 `status='queued'` 命中）。

    事件终态按 ``final_status`` 走 `_cascade_event_terminal`（cancelled → 事件 cancelled），
    不再固定写 failed（QA 复审 Required 2）。

    ``commit``：提交回调，由调用方注入其游标所属连接的提交方式；缺省按游标连接提交
    （QA 复审 Required 1：不得无条件提交 mgmt/主库连接）。
    """
    _now = _now_iso()
    try:
        _row = cursor.execute("SELECT errors, event_seq FROM agent_tasks WHERE id=?",
                              (task_id,)).fetchone()
    except Exception:  # noqa: BLE001
        _row = None
    _errors = (_row[0] or "") if _row else ""
    _event_seq = _row[1] if _row else 0
    _new_errors = _append_diag(_errors, diag)
    if error_code:
        # Issue #6146：终态错误码结构化落 errors（不只藏在 result_text 文案里），
        # 值班/验收可直接按 error_code=queue_wait_timeout 检索。
        try:
            _parsed_err = json.loads(_new_errors)
            if isinstance(_parsed_err, list):
                _parsed_err.append({
                    "error_code": str(error_code),
                    "task_id": str(task_id),
                    "reason": str(text or "")[:500],
                })
                # Issue #6146 QA P3：超限按条目丢弃最早项，不从 JSON 中间截断。
                _new_errors = _bounded_json_list(_parsed_err)
        except Exception as e:  # noqa: BLE001 - 解析失败保持原 errors 原文
            log.debug(f"queue_starve: errors json parse failed task={task_id}: {e}")
    _exit_code = -1 if final_status == "cancelled" else 1
    try:
        cursor.execute(
            "UPDATE agent_tasks SET status=?, result_text=?, errors=?, exit_code=?, "
            "completed_at=?, stream_ended=1 WHERE id=? AND status='queued'",
            (final_status, text, _new_errors, _exit_code, _now, task_id))
        if cursor.rowcount <= 0:
            return False
        log.warning(f"{log_scope}: task {task_id} -> {final_status}: {text}")
        # 同事务回写关联事件终态，避免事件长挂 running；状态映射与任务终态一致。
        if _event_seq:
            try:
                from src.domains.runtime.engine.service import _cascade_event_terminal
                _cascade_event_terminal(
                    cursor, _event_seq, final_status, exit_code=_exit_code,
                    task_status=final_status, task_result_text=text, task_id=task_id)
            except Exception as _ce:  # noqa: BLE001 - 事件收敛失败不得回滚任务终态
                log.warning(f"{log_scope}: cascade event {_event_seq} for task "
                            f"{task_id} failed: {_ce}")
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"{log_scope}: converge task {task_id} failed: {e}")
        return False


def mark_warned(cursor, *, task_id: str, commit=None) -> bool:
    """落「已告警」持久化标记（只改 `errors`，不动状态/结果），返回是否首次写入。

    ``commit`` 语义同 :func:`converge_queued_task`：提交游标所属连接，不误提交主库。
    """
    try:
        _row = cursor.execute("SELECT errors FROM agent_tasks WHERE id=? AND status='queued'",
                              (task_id,)).fetchone()
    except Exception as e:  # noqa: BLE001
        log.debug(f"queue_starve: warn marker read failed for {task_id}: {e}")
        return False
    if not _row:
        return False
    _errors = _row[0] or ""
    if already_warned(_errors):
        return False
    _marker = f"{_WARN_MARKER}{_now_iso()}"
    _new = _append_diag(_errors, _marker)
    try:
        cursor.execute("UPDATE agent_tasks SET errors=? WHERE id=? AND status='queued'",
                       (_new[:_MAX_ERRORS_TEXT], task_id))
        if cursor.rowcount <= 0:
            return False
        _commit_cursor_scope(cursor, commit)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"queue_starve: warn marker write failed for {task_id}: {e}")
        return False


def _commit_cursor_scope(cursor, commit=None) -> None:
    """提交**游标所属连接**，绝不无条件提交 mgmt/主库连接（QA 复审 Required 1）。

    优先级：
    1. 调用方注入的 ``commit`` 回调（enqueue → `_rt_db.commit`；own sweeper → 无操作）；
    2. 游标自身的 ``connection.commit()``（own-DSN 的 `_CompatCursor` / sqlite 均可）；
    3. 兜底才回落到进程主库 ``with db_lock: db.commit()``（legacy 无 connection 属性的游标）。
    """
    try:
        if commit is not None:
            commit()
            return
        _conn = getattr(cursor, "connection", None)
        if _conn is not None:
            _conn.commit()
            return
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.commit()
    except Exception as e:  # noqa: BLE001
        log.debug(f"queue_starve commit failed: {e}")


def already_warned(errors_text: str) -> bool:
    """该任务是否已发过「排队饿死」WARN（持久化标记，跨扫描周期/重启有效）。"""
    return _WARN_MARKER in (errors_text or "")


def _record_starved_metric(pool_tag: str, repo_key: str) -> None:
    """指标 +1（埋点绝不拖垮扫描主链路）。"""
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_queue_starved(pool_tag, repo_key)
    except Exception as e:  # noqa: BLE001
        log.debug(f"queue_starve: metric record skipped: {e}")


@contextlib.contextmanager
def _default_cursor_factory():
    """默认游标来源（sweeper 会注入 `cleanup._sweep_cursor` 自己的连接/锁态）。"""
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _age_seconds(created_at, now: float) -> float | None:
    """created_at（ISO 文本）距现在秒数；解析失败返回 None（不判死）。"""
    if not created_at:
        return None
    try:
        dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, now - dt.timestamp())


def sweep_queue_starved_once(*, cursor_factory=None, commit=None,
                             warn_seconds: int | None = None,
                             cancel_seconds: int | None = None,
                             min_age_seconds: int | None = None,
                             task_ids: list[str] | None = None,
                             now: float | None = None) -> int:
    """`queued ∧ runtime_id=0` 龄期收敛（Issue #4443）。返回本轮回写终态的任务数。

    每轮对每条排队任务：
    - 结构性空候选（再探测）→ `failed` + 结构化原因（不等阈值，避免无谓滞留）；
    - 年龄 ≥ 硬阈值 → `cancelled` + 结构化原因 + 事件终态；
    - 年龄 ≥ 软阈值且未告警 → 一条 WARN + 指标 +1 + `errors` 落持久化标记（**只告警一次**）。

    - ``commit``：提交回调（cleanup 传 `_commit`；own 模式无操作 / legacy 主库提交）。
      缺省时由 `_commit_cursor_scope` 按游标所属连接提交。
    - ``task_ids``：测试作用域（只扫这些 task id），生产缺省扫描全库；避免共享测试库
      其它滞留 queued 行让断言抖动（QA 复审 Required 5）。

    不触碰 `dispatched` / `running` / `pending_self_report`（已认领任务归既有回收口径）。
    """
    if not sweep_enabled():
        return 0
    _warn, _cancel, _min_age = thresholds()
    _warn = _warn if warn_seconds is None else int(warn_seconds)
    _cancel = _cancel if cancel_seconds is None else int(cancel_seconds)
    _min_age = _min_age if min_age_seconds is None else int(min_age_seconds)
    if _cancel < _warn:
        _cancel = _warn
    _now = time.time() if now is None else float(now)
    factory = cursor_factory or _default_cursor_factory
    _ids = [str(i) for i in (task_ids or []) if str(i or "").strip()]
    converged = 0
    try:
        with factory() as c:
            _sql = ("SELECT id, pool_tag, pool_agent_type, repo_key, user_id, created_at, errors "
                    "FROM agent_tasks WHERE status='queued' AND runtime_id=0")
            _params: tuple = ()
            if _ids:
                _sql += f" AND id IN ({','.join('?' * len(_ids))})"
                _params = tuple(_ids)
            try:
                rows = c.execute(_sql, _params).fetchall()
            except Exception as e:  # noqa: BLE001
                log.warning(f"queue_starve: queued task scan failed: {e}")
                return 0
            for tid, pool_tag, pool_agent_type, repo_key, uid, created_at, errors in (rows or []):
                # 与入队闸门同一路由标签来源（pool_tag 优先，退 pool_agent_type），
                # 否则仅 pool_agent_type 的任务入队通过后永远不会被龄期扫描。
                _tag = (pool_tag or pool_agent_type or "").strip()
                # Issue #6147：逐任务独立 try/except——单行脏数据（如 UUID user_id 的
                # 历史裸 int()）只跳过该行并记结构化诊断，不得中断整轮龄期扫描。
                try:
                    age = _age_seconds(created_at, _now)
                    if age is None or age < _min_age:
                        continue
                    if not _tag:
                        continue
                    probe = probe_claim_candidates(
                        c, pool_tag=_tag, repo_key=repo_key or "", user_id=uid or 0)
                    if probe.structural:
                        if apply_structural_gate(c, task_id=tid, probe=probe,
                                                 waited_seconds=age, commit=commit):
                            converged += 1
                            _record_starved_metric(probe.pool_tag, probe.repo_key)
                        continue
                    if age >= _cancel:
                        if converge_queued_task(
                                c, task_id=tid, final_status="cancelled",
                                text=timeout_text(probe, age, _cancel),
                                log_scope="queue_starved_sweep",
                                diag=f"queue_starved_{REASON_WAIT_TIMEOUT}={_now_iso()}",
                                error_code=REASON_WAIT_TIMEOUT,
                                commit=commit):
                            converged += 1
                            _record_starved_metric(_tag, repo_key or "")
                        continue
                    if age >= _warn and not already_warned(errors or ""):
                        if mark_warned(c, task_id=tid, commit=commit):
                            log.warning(
                                f"queue_starved: repo_key={repo_key or '-'} pool_tag={_tag} "
                                f"waited_seconds={int(age)} threshold_seconds={_warn} "
                                f"candidate_count={probe.scope_engines} "
                                f"reason_code={REASON_WAIT_WARN} task={tid}（Issue #4443）")
                            _record_starved_metric(_tag, repo_key or "")
                except Exception as e:  # noqa: BLE001
                    log.warning(
                        f"queue_starve: sweep task skipped task={tid} "
                        f"repo_key={repo_key or '-'} pool_tag={_tag or '-'} "
                        f"error_type={type(e).__name__} error={e}")
                    continue
    except Exception as e:  # noqa: BLE001
        log.warning(f"queue_starve: sweep failed: {e}")
    return converged