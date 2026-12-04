"""沙箱平台限流/资源耗尽失败分类（Issue #4888）。

背景：88-sandbox 两台引擎因连续 4 次 `ProcessKilled/throttled` 被计为引擎自身失败，
健康分跌破 30 后被 `filter_healthy` 剔除，沙箱流水线停摆。本模块把「沙箱平台资源/
限流」与「引擎自身失败」在失败链上分开：

1. **结构化判定**：只读 `failure_info.error_type/message` 与服务端构造的失败上报文本
   （其中含 CubeMaster 130597 / no more resource）；禁止读 `result_text`，避免业务
   输出 "throttled" 被误赦免。
2. **回队优先于判死**：命中 → 原子把任务回 `queued`（释放槽位、事件回 pending），
   `service.fail_task` 据此跳过 failed 写入；queued 收到迟到 failed 由幂等守卫拦截。
3. **可观测**：`agent_tasks.errors` 维护单条累计条目 `SANDBOX_RESOURCE_STATS`
   （throttled/resource/requeue 计数 + provider），供看板与告警聚合。
4. **历史订正**：`correct_failed_tasks()` 按 events.failure_info 结构化证据把已污染
   的 failed 行标记 `failure_category='sandbox_resource'`（保留原 status/errors 审计），
   健康分聚合据此排除；订正后对命中引擎 `force_refresh` 重算 `runtime_health_scores`
   落盘（只清内存缓存不清表），恢复 17953/17954 可**当轮**被 `filter_healthy` 选中。
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.kernel.config import log

#: errors 累计条目签名（看板/告警按此聚合）
STATS_CODE = "SANDBOX_RESOURCE_STATS"
#: 历史订正审计条目（只追加，不覆盖原失败记录）
CORRECTED_CODE = "SANDBOX_RESOURCE_CORRECTED"
#: 健康分聚合排除的失败类别值
FAILURE_CATEGORY = "sandbox_resource"

REASON_THROTTLED = "throttled"
REASON_NO_MORE_RESOURCE = "no_more_resource"
REASON_PLATFORM_RESOURCE = "platform_resource"

#: structured ProcessKilled 类别（exit<0 时 failure_info_for_exit 产出）
_KILLED_ERROR_TYPES = ("ProcessKilled", "SandboxEvicted")

_RESOURCE_MARKERS = (
    (REASON_PLATFORM_RESOURCE, re.compile(r"\b130597\b", re.I)),
    (REASON_NO_MORE_RESOURCE, re.compile(r"no\s*more\s*resource|out\s*of\s*resource", re.I)),
    (REASON_THROTTLED, re.compile(r"\bthrottl(?:e|ed|ing)\b", re.I)),
)

#: 云沙箱 probe 证据新鲜度（秒）：模板探测成功才写 probe_last，健康分只认该窗口内的
#: 证据，平台恢复后 10 分钟内可自动消除异常。
#: **env 单一读取入口**：health_scorer（证据判定）与 cloud_worker（刷新节拍）都从这里
#: 取值，避免各自读一遍 SANDBOX_PROBE_EVIDENCE_TTL_SECONDS 导致口径漂移（PR #2481 复审）。
try:
    # CS3-08（QA 双轨第 21 轮 Required）：坏 env 值（如 "600s"）不得炸模块 import
    # ——本模块被 health_scorer/cloud_worker import，炸了会拖挂启动与路由链。
    # 与 sandbox_capacity._REJECT_WINDOW_S / service 容量 env 同口径：回落缺省 600
    # 并留 warning，运维在日志里可见异常值。
    PROBE_EVIDENCE_TTL_SECONDS = int(os.environ.get("SANDBOX_PROBE_EVIDENCE_TTL_SECONDS", "600"))
except (TypeError, ValueError):
    PROBE_EVIDENCE_TTL_SECONDS = 600
    logging.getLogger("devops-bot").warning(
        "SANDBOX_PROBE_EVIDENCE_TTL_SECONDS bad value %r, fallback to 600",
        os.environ.get("SANDBOX_PROBE_EVIDENCE_TTL_SECONDS"))
#: probe 证据过期时的强制刷新间隔上限（秒）：Issue #4888 验收「平台恢复后 10 分钟内
#: 自愈」等价于「证据过期后重探节拍 ≤ 300s」。这是硬上限，env 只能调低不能放宽——
#: 放宽即等于接受恢复自愈超过 10 分钟。
PROBE_EVIDENCE_REFRESH_SECONDS = 300


def probe_evidence_refresh_seconds() -> int:
    """证据过期时的 probe 刷新间隔（秒）：env `PROBE_EVIDENCE_REFRESH_INTERVAL` 可调低。

    硬上限 300s（`PROBE_EVIDENCE_REFRESH_SECONDS`）：恢复探测不得被更长的退避推迟，
    否则引擎会一直在「证据过期」的排除态里等下一轮，超出 Issue #4888 的 10 分钟 SLA。
    """
    try:
        _raw = int(os.environ.get("PROBE_EVIDENCE_REFRESH_INTERVAL",
                                  str(PROBE_EVIDENCE_REFRESH_SECONDS)))
    except (TypeError, ValueError):
        _raw = PROBE_EVIDENCE_REFRESH_SECONDS
    return max(30, min(_raw, PROBE_EVIDENCE_REFRESH_SECONDS))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _marker(text: Any) -> str:
    _txt = str(text or "")
    for reason, rx in _RESOURCE_MARKERS:
        if rx.search(_txt):
            return reason
    return ""


def classify_failure(failure_info: Optional[dict] = None, *,
                     error: Any = "", exit_code: Any = None) -> Dict[str, Any]:
    """结构化判定是否沙箱平台资源/限流失败。

    返回 `{infra, reason, matched, error_type}`。`infra=True` 仅当：
    - failure_info.message 或失败上报文本命中资源标记；且
    - 该标记是平台资源码 130597 / no_more_resource，或失败类型为 ProcessKilled /
      SandboxEvicted / exit_code<0（被平台杀），或标记为 throttled 且伴随被终止语义。
    普通业务失败（exit=1、error_type=ProcessExitError）即使文本含 `throttled` 不命中。
    """
    info = failure_info if isinstance(failure_info, dict) else {}
    _et = str(info.get("error_type") or "")
    _msg = str(info.get("message") or "")
    _reason = _marker(_msg) or _marker(error)
    if not _reason:
        return {"infra": False, "reason": "", "matched": "", "error_type": _et}
    try:
        _code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        _code = None
    _killed = _et in _KILLED_ERROR_TYPES or (_code is not None and _code < 0)
    if _reason in (REASON_PLATFORM_RESOURCE, REASON_NO_MORE_RESOURCE) or _killed:
        return {"infra": True, "reason": _reason, "matched": _reason, "error_type": _et}
    return {"infra": False, "reason": _reason, "matched": "missing_terminated_context",
            "error_type": _et}


def parse_errors(raw: Any) -> List[Any]:
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return [str(raw)]
    return value if isinstance(value, list) else [str(value)]


def _append_stats(task_id: str, *, reason: str, provider: str, error: str = "",
                  requeued: bool = False, active: Any = None, maximum: Any = None,
                  cursor=None) -> Dict[str, int]:
    """累计写一条 `SANDBOX_RESOURCE_STATS`（不增 errors 槽位）。

    连接来源（Issue #4888 审查 F3 / PG1，2026-12-02）：agent_tasks 归 runtime 域。
    **禁止同域嵌套事务**（QA 第 6 轮 C1）：调用方已持有 runtime 域事务游标时必须
    透传 ``cursor`` 复用同一事务——嵌套再开 ``transaction_for("runtime")`` 在域路由
    下是第二条连接，对已被外层持锁的同一行 UPDATE 会锁等待失败；主库分支下内层
    commit 会提前提交外层未完成的写。仅独立调用（无外层事务）时才自建事务。

    指标写入失败（本函数 ``except`` 吞掉）只丢指标条目，不影响外层事务已执行的
    回队写入——回队主路径优先，指标是 best-effort（原有语义保持）。
    """
    from src.kernel.db_registry import transaction_for

    now = _now_iso()
    out = {"throttled_count": 0, "resource_count": 0, "requeue_count": 0}
    try:
        import contextlib
        with (contextlib.nullcontext(cursor) if cursor is not None
              else transaction_for("runtime")) as c:
            # CS7-10（QA 双轨第 8/9 轮）：读改写改 CAS 乐观并发——原 SELECT+UPDATE
            # 在域路由（独立连接）下并发进程会丢计数（本仓 FOR UPDATE 因 mysql_compat
            # 对 SELECT 自动提交而不可用，见 service.py #990 注）。UPDATE 以
            # 「errors 仍等于读取值」为前置（COALESCE 双方言同构，兼容 NULL），
            # rowcount=0 即并发写入抢先 → 重读重试（上限 3 次）；仍冲突则放弃本轮
            # 指标（best-effort 语义不变，只丢计数不阻断回队）。
            for _attempt in range(3):
                row = c.execute("SELECT errors FROM agent_tasks WHERE id=?",
                                (task_id,)).fetchone()
                if not row:
                    return out
                entries = parse_errors(row[0])
                prior: Dict[str, Any] = {}
                kept: List[Any] = []
                for entry in entries:
                    if isinstance(entry, dict) and entry.get("error_code") == STATS_CODE:
                        prior = entry
                    else:
                        kept.append(entry)
                out = {
                    "throttled_count": int(prior.get("throttled_count") or 0),
                    "resource_count": int(prior.get("resource_count") or 0),
                    "requeue_count": int(prior.get("requeue_count") or 0),
                }
                if reason == REASON_THROTTLED:
                    out["throttled_count"] += 1
                else:
                    out["resource_count"] += 1
                if requeued:
                    out["requeue_count"] += 1
                entry = {
                    "error_code": STATS_CODE,
                    "reason": reason,
                    "provider": provider or "",
                    "throttled_count": out["throttled_count"],
                    "resource_count": out["resource_count"],
                    "requeue_count": out["requeue_count"],
                    "first_seen_at": prior.get("first_seen_at") or now,
                    "last_seen_at": now,
                    "last_error": str(error or "")[:300],
                }
                if active is not None:
                    entry["active_count"] = int(active)
                if maximum is not None:
                    entry["max_sandboxes"] = int(maximum)
                kept.append(entry)
                # PR #2481 复审（Nit）：此前 `kept[-5:]` 拿**整个** errors 列表切片，会把与本类
                # 资源统计无关的历史审计条目（其它 error_code）一起丢掉。本函数只维护唯一一条
                # SANDBOX_RESOURCE_STATS（上面循环已按 error_code 取出 prior），其它条目原样保留。
                c.execute(
                    "UPDATE agent_tasks SET errors=? "
                    "WHERE id=? AND COALESCE(errors,'')=COALESCE(?,'')",
                    (json.dumps(kept, ensure_ascii=False), task_id, row[0]))
                if int(getattr(c, "rowcount", 0) or 0):
                    return out
            log.warning(f"sandbox_resource: stats CAS retry exhausted for {task_id} "
                        f"(concurrent writers); dropping this metric increment")
        return out
    except Exception as e:  # noqa: BLE001 - 指标失败不得阻断回队主路径
        log.warning(f"sandbox_resource: record stats failed for {task_id}: {e}")
        return out


def _provider_of(task: Optional[dict]) -> str:
    task = task or {}
    try:
        return str(task.get("sandbox_provider") or "")
    except Exception:
        return ""


def _requeue_for_infra(task_id: str, *, reason: str, provider: str, error: str = "",
                       active: Any = None, maximum: Any = None) -> bool:
    """把仍在跑/已派发的任务原子回队，并写累计指标 + 事件回 pending。

    同一事务：确认代次状态、回队、释放槽位、事件回 pending、写指标一次完成，
    避免并发终态覆盖。queued 已回队视为幂等成功（不重复写事件）。

    连接来源（Issue #4888 审查 F3 / PG1）：agent_tasks/events 归 runtime 域，
    走 ``transaction_for("runtime")``（域连接独立事务/主库分支自带进程锁+提交）。
    """
    from src.kernel.db_registry import transaction_for

    ok = False
    try:
        with transaction_for("runtime") as c:
            row = c.execute(
                "SELECT runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, status "
                "FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                return False
            runtime_id, event_seq, pool_tag, pool_agent_type, agent_type, status = row
            if (status or "") == "queued":
                _append_stats(task_id, reason=reason, provider=provider, error=error,
                              requeued=False, active=active, maximum=maximum, cursor=c)
                return True
            if (status or "") not in ("running", "dispatched"):
                return False
            _tag = pool_tag or (agent_type or "")
            _pool_agent_type = pool_agent_type or (agent_type or "")
            now = _now_iso()
            c.execute(
                "UPDATE agent_tasks SET status='queued', started_at=NULL, runtime_id=0, "
                "stream_ended=0, self_reported=0, exit_code=NULL, result_text='', "
                "pool_tag=?, pool_agent_type=?, created_at=? "
                "WHERE id=? AND status IN ('running','dispatched')",
                (_tag, _pool_agent_type, now, task_id))
            ok = c.rowcount > 0
            if ok:
                if runtime_id:
                    try:
                        from src.domains.runtime.engine.service import release_busy_slot
                        release_busy_slot(runtime_id, cursor=c)
                    except Exception as e:  # noqa: BLE001
                        log.warning(f"sandbox_resource: release_busy_slot {runtime_id} failed: {e}")
                if event_seq:
                    try:
                        c.execute(
                            "UPDATE events SET status='pending', result=? "
                            "WHERE seq=? AND status IN ('running','pending')",
                            ("沙箱平台限流/资源不足，任务已自动回队重试（非引擎失败）", event_seq))
                    except Exception as e:  # noqa: BLE001
                        log.warning(f"sandbox_resource: sync event pending failed for {task_id}: {e}")
            _append_stats(task_id, reason=reason, provider=provider, error=error,
                          requeued=ok, active=active, maximum=maximum, cursor=c)
            # transaction_for 出块即提交（域连接事务/主库锁内 commit），无显式 db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning(f"sandbox_resource: requeue failed for {task_id}: {e}", exc_info=True)
        return False
    if ok:
        try:
            from src.domains.runtime.engine.service import report_messages
            report_messages(task_id, [{
                "type": "task:retry",
                "data": "沙箱平台限流/资源不足，任务已自动回队（非引擎失败，不计健康分）",
            }])
        except Exception as e:  # noqa: BLE001
            log.debug(f"sandbox_resource: notify retry failed for {task_id}: {e}")
    return ok


def handle_task_failure(task_id: str, task: Optional[dict], *, failure_info: Optional[dict] = None,
                        error: Any = "", exit_code: Any = None) -> Optional[str]:
    """`service.fail_task` 判死钩子。

    返回：`"requeued"` 已回队 / `"already_requeued"` 已是 queued 幂等 / `None` 非本类。
    """
    cls = classify_failure(failure_info, error=error, exit_code=exit_code)
    if not cls.get("infra"):
        return None
    status = str((task or {}).get("status") or "")
    if status and status not in ("running", "dispatched", "queued"):
        return None
    provider = _provider_of(task)
    if status == "queued":
        _append_stats(task_id, reason=cls["reason"], provider=provider, error=error,
                      requeued=False)
        log.info(f"sandbox_resource: task {task_id} already queued, skip late failed "
                 f"(reason={cls['reason']})")
        return "already_requeued"
    ok = _requeue_for_infra(task_id, reason=cls["reason"], provider=provider, error=error)
    if ok:
        log.info(f"sandbox_resource: task {task_id} requeued (reason={cls['reason']}, "
                 f"provider={provider or '-'}) — skip fail_task")
        return "requeued"
    return None


def correct_failed_tasks(runtime_ids: Optional[List[int]] = None, dry_run: bool = False) -> Dict[str, Any]:
    """一次性订正历史污染：结构化命中沙箱资源失败 → failure_category 标记。

    不改变 status/exit_code/result_text（保留审计与原终态），只写健康分聚合维度。
    订正后对**实际被订正的引擎**强制重算健康分落盘（见 `_recompute_health_for`）。
    返回 `{scanned, corrected, ids, dry_run, runtimes}`；dry_run=True 只扫描不写。

    锁作用域（Issue #3927 / QA 第 6 轮 C2，2026-12-02）：批量扫描**不得在进程级
    db_lock 临界区内做 N+1 读**。读阶段拆成「fetchall 短临界区 + 锁外分类 + events
    分块批量取（每块一个短临界区）」——cursor_for 主库分支的 db_lock 只在单个
    查询执行期间持有；分类/审计串构造全部在锁外完成。
    """
    from src.kernel.db_registry import cursor_for

    rids = [int(r) for r in (runtime_ids or []) if r]
    where = "status='failed' AND COALESCE(failure_category,'')=''"
    params: List[Any] = []
    if rids:
        where += " AND runtime_id IN (" + ",".join("?" for _ in rids) + ")"
        params.extend(rids)
    scanned = 0
    ids: List[str] = []
    # 订正命中的引擎集合：全量订正（runtime_ids=None）时必须从**订正行本身**派生，
    # 否则 `for rid in rids or []` 空转、一条健康分都不重算（PR #2481 复审 Optional）。
    affected: set = set()
    # 读阶段一（短临界区）：单条 fetchall 取任务行，锁即取即放（#3927：分类/串构造
    # 全部移出临界区）。连接来源（QA 第 6 轮 C2 + F3/PG1）：runtime 域游标。
    rows: List[Any] = []
    with cursor_for("runtime") as c:
        rows = list(c.execute(
            f"SELECT id, event_seq, errors, runtime_id FROM agent_tasks WHERE {where}", tuple(params)
        ).fetchall() or [])
    scanned = len(rows)
    # 读阶段二（锁外准备 + 分块短临界区）：events 批量取，消除 N+1（原实现逐行
    # _read_event_failure_info 在锁内往返 N 次；每块 IN 查询一个短临界区）。
    infos: Dict[Any, dict] = {}
    # CS3-08（QA 双轨第 7 轮）：历史脏 event_seq（SQLite INTEGER 列可存文本）不得
    # 中断全量订正——容错转换，坏行 log.debug 记录后跳过（原逐行 helper 同语义）。
    _seqs: List[int] = []
    _skipped_seq = 0
    for _t, s, _e, _r in rows:
        if not s:
            continue
        try:
            _seqs.append(int(s))
        except (TypeError, ValueError):
            _skipped_seq += 1
    if _skipped_seq:
        # 双轨第 8 轮 CS8-02：跳过计数必须有运维可见出口——debug 常开级别区分不了
        # 「零跳过」与「有跳过但没开 debug 日志」，订正覆盖率缺口会失明。warning
        # 一次性汇总（每轮订正至多一条，非逐行刷屏）。
        log.warning(f"sandbox_resource: correct_failed_tasks skipped "
                    f"{_skipped_seq} row(s) with non-numeric event_seq "
                    f"(correction coverage gap — inspect agent_tasks.event_seq)")
    _seqs = sorted(set(_seqs))
    from src.domains.runtime.agents.failure_info import parse_failure_info
    # CS3-01（QA 双轨第 7 轮）：解析失败记录 seq 定位，运维可追订正覆盖率缺口。
    # 批大小 500 出处（架构守护第 7 轮 I5）：低于 SQLite 默认 999 可绑定变量上限
    # （旧版）与 MySQL 占位符上限，是保守分块——勿当可随意放大的魔鬼数字。
    for _i in range(0, len(_seqs), 500):
        _chunk = _seqs[_i:_i + 500]
        with cursor_for("runtime") as c:
            _q = ("SELECT seq, failure_info FROM events WHERE seq IN ("
                  + ",".join("?" for _ in _chunk) + ")")
            for _seq, _fi in (c.execute(_q, tuple(_chunk)).fetchall() or []):
                if not _fi:
                    continue
                try:
                    infos[_seq] = parse_failure_info(_fi)
                except Exception as _pe:  # noqa: BLE001 - 单条解析失败只丢该条
                    log.debug(f"sandbox_resource: parse failure_info failed "
                              f"seq={_seq}: {_pe}")

    pending: List[tuple] = []  # (task_id, errors_json)
    for tid, event_seq, errors_raw, row_rid in rows:
        info = infos.get(event_seq) or {}
        cls = classify_failure(info, error="", exit_code=info.get("exit_code"))
        if not cls.get("infra"):
            continue
        ids.append(tid)
        try:
            if int(row_rid or 0) > 0:
                affected.add(int(row_rid))
        except (TypeError, ValueError):
            pass
        if dry_run:
            continue
        entries = parse_errors(errors_raw)
        entries = [e for e in entries
                   if not (isinstance(e, dict) and e.get("error_code") == CORRECTED_CODE)]
        entries.append({
            "error_code": CORRECTED_CODE,
            "failure_category": FAILURE_CATEGORY,
            "reason": cls["reason"],
            "corrected_at": _now_iso(),
            "note": "historical correction for Issue #4888; original status/errors preserved",
        })
        # 只重写本条订正审计条目，其它 errors 条目原样保留（同上，不用 [-5:] 整表切片）
        pending.append((tid, json.dumps(entries, ensure_ascii=False)))
    if pending:
        # 连接来源（Issue #4888 审查 F3 / PG1）：agent_tasks 归 runtime 域，域事务
        # 写回（域连接独立事务/主库分支锁内提交），不再占进程库连接。
        from src.kernel.db_registry import transaction_for
        with transaction_for("runtime") as c:
            for tid, payload in pending:
                c.execute(
                    "UPDATE agent_tasks SET failure_category=?, errors=? WHERE id=?",
                    (FAILURE_CATEGORY, payload, tid))
    if not dry_run and affected:
        _recompute_health_for(sorted(affected))
    log.info(f"sandbox_resource: correct_failed_tasks scanned={scanned} corrected={len(ids)} "
             f"dry_run={dry_run} runtimes={sorted(affected)} ids={ids[:20]}")
    return {"scanned": scanned, "corrected": len(ids), "ids": ids, "dry_run": dry_run,
            "runtimes": sorted(affected)}


def _recompute_health_for(runtime_ids: List[int]) -> None:
    """订正后强制重算并落盘 `runtime_health_scores`（Issue #4888 / PR #2481 复审 Optional）。

    `health_scorer.get_health_score` 的读路径就是 `runtime_health_scores` 持久化行
    （`force_refresh=False` 分支），`invalidate_cache` 只清内存缓存、**不清表**：只清缓存
    的话 `filter_healthy` 仍会读到订正前的旧低分，最长要等下一轮 60s 刷新才生效。
    这里逐个 `force_refresh=True` 现算落盘，订正即对派发链路可见。
    """
    if not runtime_ids:
        return
    try:
        from src.domains.runtime.engine import health_scorer
    except Exception as e:  # noqa: BLE001 - 重算失败不得推翻已完成的订正
        log.warning(f"sandbox_resource: health_scorer unavailable for recompute: {e}")
        return
    for rid in runtime_ids:
        try:
            health_scorer.invalidate_cache(int(rid))
            health_scorer.get_health_score(int(rid), force_refresh=True)
        except Exception as e:  # noqa: BLE001
            log.warning(f"sandbox_resource: recompute health for runtime {rid} failed: {e}")
