from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.bulk_read import SQL_IN_TERMS
from src.kernel.db_errors import DB_ERRORS
from src.kernel.user_ids import has_user_id, norm_uid

REASON_NO_TAG_CAPABILITY = "no_tag_capability"
REASON_NO_SCOPE_COVERAGE = "no_scope_coverage"
# Issue #6719：判死归因与候选探测共用同一 reason_code——广播关闭时统一输出
# `broadcast_disabled`（与 service._classify_unclaimed_reason 的桶同名）。
REASON_BROADCAST_DISABLED = "broadcast_disabled"
# Issue #6719：广播关闭候选全部满载——容量优先于广播归因，与 900s 分类器同名。
REASON_ALL_BUSY = "all_busy"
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

# 结构性空集只含「数学上无候选」两类；broadcast_disabled 属可运维恢复项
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
    return _env_flag("QUEUE_STARVED_GATE", True)


def sweep_enabled() -> bool:
    return _env_flag("QUEUE_STARVED_SWEEP", True)


def thresholds() -> tuple[int, int, int]:
    warn = _env_int("QUEUE_STARVED_WARN_SECONDS", DEFAULT_WARN_SECONDS)
    cancel = _env_int("QUEUE_STARVED_CANCEL_SECONDS", DEFAULT_CANCEL_SECONDS)
    if cancel < warn:
        cancel = warn
    return warn, cancel, _env_int("QUEUE_STARVED_MIN_AGE_SECONDS", DEFAULT_MIN_AGE_SECONDS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CandidateProbe:

    pool_tag: str
    repo_key: str = ""
    total_runtimes: int = 0
    tag_engines: int = 0
    scope_engines: int = 0
    broadcast_off_engines: int = 0
    reason_code: str = ""

    @property
    def structural(self) -> bool:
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
    raw = str(value if value is not None else "").strip()
    try:
        return int(raw), raw
    except (TypeError, ValueError):
        return 0, raw


def _scope_covers(scope, owner_id, owner_name, repo_key: str, user_id,
                  uid_resolver=None, explicit_set: bool = False,
                  cred_id: int | None = None,
                  repo_keys_resolver=None) -> bool:
    scope = (scope or "global").strip().lower()
    owner_id = (owner_id or "").strip()
    owner_name = (owner_name or "").strip()
    if scope == "repo":
        # Issue #5237/#7246：repo 档覆盖 = 主仓库 ∪ 凭据绑定集合，与认领候选/派发判官
        # 同尺。owner_id 为空不再短路早退——空归属集合按 repo_set_excludes 排除（与
        # 认领侧 IN (NULL) 恒不命中同义），非空绑定集合照常覆盖；仅 repo_key 为空时
        # 保留上下文缺失 fail-open。
        from src.domains.runtime.public import (
            credential_repo_set_with_primary, normalize_repo_names, repo_set_excludes)
        from src.kernel.repo_key import from_repo_key, repo_key_claim_fold
        _repo_norm = repo_key_claim_fold((from_repo_key(repo_key or "") or "").strip())
        if not _repo_norm:
            return False
        # credential_repo_set_with_primary 对 cache 命中项原样返回，故注入的绑定集合
        # 须先并入主仓库再入缓存（resolver 只读绑定表；主仓库兜底在本函数补齐）。
        _cid = int(cred_id or 0)
        _cache = None
        if _cid and repo_keys_resolver is not None:
            _own: set[str] = set()
            try:
                _own = normalize_repo_names(repo_keys_resolver(_cid))
            except DB_ERRORS as _e:  # 库故障回退主仓库单值（fail-open），但要留痕：
                # 这条回退正是本 Issue 修的误拒路径，静默回退等于把缺陷藏起来。
                log.error(f"queue_starve: scope covers repo set resolve failed "
                          f"cred={_cid}: {_e}")
            _primary = repo_key_claim_fold((from_repo_key(owner_id) or "").strip())
            if _primary:
                _own.add(_primary)
            _cache = {_cid: _own}
        _own_set = credential_repo_set_with_primary(_cid, owner_id, cache=_cache,
                                                    log_tag="queue_starve")
        return not repo_set_excludes(_own_set, _repo_norm)
    if scope == "user":
        if not owner_name or not has_user_id(user_id):
            return False
        if not explicit_set:
            # 广播池只用全局/仓库机器；个人机只能被场景显式选中。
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
                           user_id: int | str = 0,
                           engine_ids: list | None = None,
                           capacity_cache: dict | None = None,
                           repo_keys_cache: dict | None = None) -> CandidateProbe:
    """探测某标签/仓库下能否产出可认领候选。

    Issue #6719：``engine_ids`` 非空时只探测显式引擎集合成员（任务级绑定），
    使 900s 安全网 / queued sweeper / 入队闸门对同一集合使用同一事实源；
    池外引擎的广播状态不得把「集合成员全关广播」伪装成有候选。

    ``capacity_cache`` 在 queued sweeper 的一轮扫描内共享，容量事实按引擎批量取
    一次、后续任务命中缓存，避免逐任务逐引擎探测容量。``repo_keys_cache`` 同理承载
    凭据归属集合（credential_id → 裸仓名集合）：sweeper 在 ``db_lock`` 持有期内逐任务
    探测，缓存若随调用新建就是按任务重读绑定表。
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
    _sel_cols = "ec.runtime_id, rc.scope, rc.owner_id, rc.owner_name, rc.id"
    _from_sql = (
        "FROM engine_capabilities ec "
        "JOIN agent_runtimes ar ON ar.id = ec.runtime_id "
        "LEFT JOIN runtime_credentials rc ON rc.id = ar.credential_id "
        "WHERE ec.enabled=1 AND (ec.tag=? OR ec.tag='all')")
    # Issue #6719：显式集合只探测成员，避免池外广播开启引擎掩盖「集合内全关」。
    _id_args: tuple = ()
    _ids: list = []
    for _x in (engine_ids or []):
        try:
            _v = int(_x)
        except (TypeError, ValueError):
            continue
        if _v > 0 and _v not in _ids:
            _ids.append(_v)
    _ids.sort()
    if _ids:
        _from_sql += f" AND ec.runtime_id IN ({','.join('?' * len(_ids))})"
        _id_args = tuple(_ids)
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
        _rows_on = cursor.execute(_sql_on, (tag, *_id_args)).fetchall()
        _rows_off = cursor.execute(_sql_off, (tag, *_id_args)).fetchall()
    except Exception as e:  # noqa: BLE001
        # 旧 schema 缺 broadcast_enabled 列 → fail-open：回退到不含广播维度的 SQL，
        # 不清空候选、不判死（WARNING 一次即可）。
        log.warning(f"queue_starve: broadcast probe unavailable, fail-open "
                    f"(schema missing broadcast_enabled?) tag={tag}: {e}")
        try:
            _rows_on = cursor.execute(
                f"SELECT DISTINCT {_sel_cols} {_from_sql}", (tag, *_id_args)).fetchall()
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
            _v = norm_uid(_mgmt_public.account_id_by_username_valid_any(
                owner_name, cursor=cursor))
        except Exception as e:  # noqa: BLE001
            log.debug(f"queue_starve: user scope resolve failed for {owner_name}: {e}")
            _v = 0
        _uid_cache[owner_name] = _v
        return _v

    _tag_ids = {int(r[0]) for r in _cap_rows} | {int(r[0]) for r in _off_rows}

    # Issue #5237：凭据归属集合（裸仓名）按 cred_id 缓存，缓存由调用方在一轮扫描内共享。
    _repo_keys_cache: dict = {} if repo_keys_cache is None else repo_keys_cache

    def _repo_keys_of(cred_id: int) -> set:
        # 轮级缓存是扫描口径（同一凭据的绑定表每轮只读一次）；读故障回退主仓库由
        # _scope_covers 在集合外单独并入 owner_id，不在此处复制「主仓库兜底」。
        if cred_id in _repo_keys_cache:
            return _repo_keys_cache[cred_id]
        _ks: set = set()
        try:
            from src.domains.runtime.public import credential_repo_set as _crs
            _ks = _crs(int(cred_id))
        except DB_ERRORS as _rke:  # 库故障回退主仓库单值（由 _scope_covers 收口）
            log.error(f"queue_starve: repo set resolve failed cred={cred_id}: {_rke}")
        _repo_keys_cache[cred_id] = _ks
        return _ks

    _on_covering = [
        r for r in _cap_rows
        if _scope_covers(r[1], r[2], r[3], repo_key or "", user_id or 0, _uid_of,
                         explicit_set=bool(_ids),
                         cred_id=(int(r[4]) if len(r) > 4 and r[4] else None),
                         repo_keys_resolver=_repo_keys_of)]
    _off_covering = [
        r for r in _off_rows
        if _scope_covers(r[1], r[2], r[3], repo_key or "", user_id or 0, _uid_of,
                         explicit_set=bool(_ids),
                         cred_id=(int(r[4]) if len(r) > 4 and r[4] else None),
                         repo_keys_resolver=_repo_keys_of)]
    covering = len(_on_covering)
    broadcast_off = len(_off_covering)
    _reason = ""

    def _any_free_slot(rows: list) -> bool:
        # Issue #6719：容量事实读失败 fail-open 到「有空槽」，不把可认领引擎提前判满载。
        # 一轮扫描内按引擎批量取一次容量事实并缓存，避免逐任务逐引擎的 SQL 扇出。
        try:
            from src.domains.runtime.engine.service import _engines_free_slot_map as _slot_map
            _ids = [int(r[0]) for r in rows]
            if capacity_cache is None:
                facts = _slot_map(cursor, _ids)
            else:
                missing = [eid for eid in _ids if eid not in capacity_cache]
                if missing:
                    fetched = _slot_map(cursor, missing)
                    # 读失败返回空：不写本轮缓存，留给下一任务重试，避免一次瞬时
                    # 失败把该引擎整轮固化为 fail-open。
                    if fetched:
                        for eid in missing:
                            capacity_cache[eid] = fetched.get(eid, True)
                facts = capacity_cache
            return any(facts.get(eid, True) for eid in _ids)
        except Exception as _ce:  # noqa: BLE001
            log.debug(f"queue_starve: capacity probe fail-open tag={tag}: {_ce}")
            return True

    if covering:
        # Issue #6719：广播开启候选全部满载时任务只是等槽释放，与 900s 分类器同归
        # all_busy，不再落 queue_wait_timeout；仍有空槽才是真正的「无 claimer 认领」。
        if not _any_free_slot(_on_covering):
            _reason = REASON_ALL_BUSY
    elif broadcast_off:
        # Issue #6719：容量优先于广播归因——广播关闭但全部满载时归 all_busy，不误报
        # broadcast_disabled。两者均属可运维恢复项，不入 _STRUCTURAL_REASONS。
        _reason = REASON_BROADCAST_DISABLED if _any_free_slot(_off_covering) else REASON_ALL_BUSY
    else:
        _reason = REASON_NO_SCOPE_COVERAGE
    return CandidateProbe(
        pool_tag=tag, repo_key=repo_key or "", total_runtimes=total,
        tag_engines=len(_tag_ids), scope_engines=covering,
        broadcast_off_engines=broadcast_off, reason_code=_reason,
    )


def _detail_kv(probe: CandidateProbe, waited_seconds: float, reason_code: str = "") -> str:
    return (f"repo_key={probe.repo_key or '-'} pool_tag={probe.pool_tag or '-'} "
            f"candidate_count={probe.scope_engines} tag_engines={probe.tag_engines} "
            f"broadcast_off_engines={probe.broadcast_off_engines} "
            f"waited_seconds={int(max(0.0, float(waited_seconds or 0.0)))} "
            f"reason_code={reason_code or probe.reason_code or '-'}")


def reason_text(probe: CandidateProbe, waited_seconds: float = 0.0,
                reason_code: str = "") -> str:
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
    elif _code == REASON_BROADCAST_DISABLED:
        human = (f"派发前置校验失败：具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 "
                 f"{probe.repo_key or '-'} 的 {probe.broadcast_off_engines} 台引擎均已关闭广播"
                 f"（broadcast_enabled=0），不再作为广播候选；这些引擎若在显式集合内仍可认领，"
                 f"但任务未被认领——请打开这些引擎的广播开关，或改绑参与广播的引擎。")
    else:
        human = "派发前置校验失败：池内无可认领引擎，任务停止派发。"
    return f"{human}（{_detail_kv(probe, waited_seconds, _code)}，Issue #4443）"


def timeout_text(probe: CandidateProbe, waited_seconds: float, cancel_seconds: int) -> str:
    _waited = int(max(0.0, float(waited_seconds or 0.0)))
    _cancel = int(cancel_seconds)
    if probe.reason_code == REASON_BROADCAST_DISABLED:
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s 仍无引擎认领，任务已自动取消："
                 f"具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 {probe.repo_key or '-'} 的 "
                 f"{probe.broadcast_off_engines} 台引擎均已关闭广播（broadcast_enabled=0），"
                 f"不再作为广播候选；这些引擎若在显式集合内仍可认领，但任务未被认领——"
                 f"请打开这些引擎的广播开关，或改绑参与广播的引擎。")
    elif probe.reason_code == REASON_ALL_BUSY:
        _cand = max(probe.scope_engines, probe.broadcast_off_engines)
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s 仍无引擎认领，任务已自动取消："
                 f"具备标签 {probe.pool_tag} 且 scope 覆盖本任务仓库 {probe.repo_key or '-'} 的 "
                 f"{_cand} 台候选引擎均已满载（all_busy）——"
                 f"请提高 max_concurrent 或新增引擎。")
    else:
        human = (f"排队 {_waited}s 超过硬阈值 {_cancel}s "
                 f"仍无引擎认领，任务已自动取消：池内存在 scope 覆盖的引擎（{probe.scope_engines} 台），"
                 f"但都没有认领——请检查引擎在线/满载/健康分与后端冷却状态。")
    # Issue #6719：广播关闭/满载的超时收敛沿用探针 reason_code，与 900s 安全网/入队闸门同名。
    _code = (probe.reason_code
             if probe.reason_code in (REASON_BROADCAST_DISABLED, REASON_ALL_BUSY)
             else REASON_WAIT_TIMEOUT)
    return f"{human}（{_detail_kv(probe, waited_seconds, _code)}，Issue #4443）"


def should_gate(*, runtime_id: int, pool_tag: str = "", pool_agent_type: str = "") -> bool:
    if not gate_enabled():
        return False
    if int(runtime_id or 0) != 0:
        return False
    return bool((pool_tag or pool_agent_type or "").strip())


def apply_structural_gate(cursor, *, task_id: str, probe: CandidateProbe,
                          waited_seconds: float = 0.0, commit=None) -> bool:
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
    while items:
        _out = json.dumps(items, ensure_ascii=False)
        if len(_out) <= _MAX_ERRORS_TEXT:
            return _out
        items.pop(0)
    return "[]"


def _append_diag(errors_text: str, diag: str) -> str:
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
    return _append_diag(errors_text, diag)


def converge_queued_task(cursor, *, task_id: str, final_status: str, text: str,
                         log_scope: str, diag: str = "", error_code: str = "",
                         commit=None) -> bool:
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
    return _WARN_MARKER in (errors_text or "")


def _record_starved_metric(pool_tag: str, repo_key: str, reason_code: str = "") -> None:
    try:
        from src.domains.insight import observability as _obs
        _obs.record_task_queue_starved(pool_tag, repo_key)
        # Issue #7400：tag→引擎映射空集单列指标，与 900s 判死归因 tag_map_empty
        # 同词典（probe 侧 reason_code 仍保留 no_tag_capability 作为结构判据）。
        if reason_code == REASON_NO_TAG_CAPABILITY:
            _obs.record_task_pool_tag_empty(pool_tag, repo_key, "tag_map_empty")
    except Exception as e:  # noqa: BLE001
        log.debug(f"queue_starve: metric record skipped: {e}")


@contextlib.contextmanager
def _default_cursor_factory():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        yield db.cursor()


def _age_seconds(created_at, now: float) -> float | None:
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
            _sql = ("SELECT id, pool_tag, pool_agent_type, repo_key, user_id, created_at, errors, "
                    "pool_engine_ids, pool_engine_uids FROM agent_tasks "
                    "WHERE status='queued' AND runtime_id=0")
            _params: tuple = ()
            if _ids:
                _sql += f" AND id IN ({','.join('?' * len(_ids))})"
                _params = tuple(_ids)
            try:
                rows = c.execute(_sql, _params).fetchall()
            except Exception as e:  # noqa: BLE001
                log.warning(f"queue_starve: queued task scan failed: {e}")
                return 0
            # 一轮扫描共享的容量事实缓存（引擎 id -> 是否有空槽）与凭据归属集合
            # （credential_id -> 裸仓名集合）——逐任务探测共用，避免锁内重查。
            _capacity_cache: dict = {}
            _repo_keys_cache: dict = {}
            # 显式 uid 集合解析成 runtime id（一轮一次，避免逐任务扫 agent_runtimes）。
            def _load_list(_raw) -> list:
                try:
                    _v = json.loads(_raw) if _raw else []
                except Exception:  # noqa: BLE001 - 脏值按空集合处理
                    return []
                return _v if isinstance(_v, list) else []

            _uid_to_rid: dict[str, int] = {}
            _uid_resolve_failed = False
            _all_uids = sorted({str(_u) for _row in (rows or [])
                                for _u in _load_list(_row[8]) if str(_u or "").strip()})
            for _start in range(0, len(_all_uids), SQL_IN_TERMS):
                _chunk = _all_uids[_start:_start + SQL_IN_TERMS]
                try:
                    _uid_rows = c.execute(
                        "SELECT engine_uid, id FROM agent_runtimes WHERE engine_uid IN "
                        f"({','.join('?' * len(_chunk))})", tuple(_chunk)).fetchall()
                    for _u, _rid in _uid_rows or []:
                        if _rid is not None:
                            _uid_to_rid[str(_u)] = int(_rid)
                except Exception as _ue:  # noqa: BLE001 - 解析失败按未知处理
                    _uid_resolve_failed = True
                    log.warning(f"queue_starve: engine uid resolve failed: {_ue}")
            for (tid, pool_tag, pool_agent_type, repo_key, uid, created_at, errors,
                 _peids, _puids) in (rows or []):
                # 与入队闸门同一路由标签来源（pool_tag 优先，退 pool_agent_type），
                # 否则仅 pool_agent_type 的任务入队通过后永远不会被龄期扫描。
                _tag = (pool_tag or pool_agent_type or "").strip()
                # Issue #6719：显式集合任务只探测集合成员，与 900s 安全网/入队闸门同源；
                # 认领侧把 pool_engine_uids 也算显式选中，这里必须同样解析，否则
                # 只填 uid 的任务会被当成广播任务探测到错误的候选集。
                if _uid_resolve_failed and _load_list(_puids):
                    # 集合成员未知时不能按「无候选」判饥饿：本轮跳过该任务。
                    continue
                _engine_ids = _load_list(_peids) + [
                    _uid_to_rid[str(_u)] for _u in _load_list(_puids)
                    if str(_u) in _uid_to_rid]
                # Issue #6147：逐任务独立 try/except——单行脏数据（如 UUID user_id 的
                # 历史裸 int()）只跳过该行并记结构化诊断，不得中断整轮龄期扫描。
                try:
                    age = _age_seconds(created_at, _now)
                    if age is None or age < _min_age:
                        continue
                    if not _tag:
                        continue
                    probe = probe_claim_candidates(
                        c, pool_tag=_tag, repo_key=repo_key or "", user_id=uid or 0,
                        engine_ids=_engine_ids, capacity_cache=_capacity_cache,
                        repo_keys_cache=_repo_keys_cache)
                    if probe.structural:
                        if apply_structural_gate(c, task_id=tid, probe=probe,
                                                 waited_seconds=age, commit=commit):
                            converged += 1
                            _record_starved_metric(probe.pool_tag, probe.repo_key,
                                                   probe.reason_code)
                        continue
                    if age >= _cancel:
                        # Issue #6719：广播关闭/满载的收敛原因码与 900s 安全网/入队闸门一致，
                        # 不再把同一事实记成 queue_wait_timeout。
                        _cancel_code = (probe.reason_code
                                        if probe.reason_code in (
                                            REASON_BROADCAST_DISABLED, REASON_ALL_BUSY)
                                        else REASON_WAIT_TIMEOUT)
                        if converge_queued_task(
                                c, task_id=tid, final_status="cancelled",
                                text=timeout_text(probe, age, _cancel),
                                log_scope="queue_starved_sweep",
                                diag=f"queue_starved_{_cancel_code}={_now_iso()}",
                                error_code=_cancel_code,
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
