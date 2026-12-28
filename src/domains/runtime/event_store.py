"""Event Store — 事件记录与查询（shared events table）"""
import json, re, threading, asyncio, random, time, contextlib, os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext as _nullcontext, contextmanager as _contextmanager
from datetime import datetime
from src.kernel.owner_db import db_pair
from src.kernel.db_registry import db_lock_held

db, db_lock = db_pair("runtime")
from src.domains.runtime.db_read import runtime_read
from src.domains.runtime.engine.result_validity import (
    is_completion_write_error_category as _is_completion_write_error_category,
)
from src.domains.runtime.pr_subscription_summary import (
    mark_pr_subscription_dirty,
    mark_pr_subscription_dirty_by_seq,
)
from src.kernel.lock_instrument import task_lock, lock_owner, event_lock
from src.kernel.config import log
from src.kernel.issue_ident import (  # Issue #3055 / Issue #6409
    is_actionable_issue_number, normalize_issue_ident, owner_scope_key)
from src.kernel.pr_scope import normalize_pr_number as _normalize_pr_number
from src.kernel.time_utils import normalize_event_time, utc_now_iso
from src.kernel.event_payload_view import payload_view_from_json
from src.kernel.a2a_context import a2a_event_context_key
from src.kernel.context_digest import build_digest, render_compact
from src.kernel.task_states import TERMINAL_TASK_STATUSES
from src.domains.runtime.db_read import runtime_read
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
from src.domains.runtime.agents.failure_info import (
    finalize_failure_info,
    failure_info_json,
    parse_failure_info,
)
from src.domains.runtime.agents.tasks_complete_check import (
    apply_missing_tasks_complete,
    annotate_result as _annotate_missing_tasks_complete,
)

_EVENTS_COLUMNS_CACHE = None

# Issue #2741：命中这些状态的事件不再占用幂等键——同键可派生新键重派。
# completed / running / dispatched / queued / timeout 维持既有幂等语义。
REPLAYABLE_EVENT_STATUSES = ("failed", "cancelled", "superseded")
FORCE_REPLAYABLE_STATUSES = ("completed", "failed", "cancelled", "superseded")


def is_replayable_status(status: str, *, force: bool = False) -> bool:
    """Issue #2741：终态事件是否允许同键重派（failed/cancelled/superseded）。

    ``force=True`` 时额外允许 completed（用于 mark_event_superseded 的强制覆盖路径）。
    """
    statuses = FORCE_REPLAYABLE_STATUSES if force else REPLAYABLE_EVENT_STATUSES
    return str(status or "").strip() in statuses


_LIKE_ESCAPE = "|"


def escape_like_literal(value: str) -> str:
    """LIKE 模式字面量转义：`|`/`%`/`_` 前置 `|`，配合 `ESCAPE '|'`（mysql_compat 规则 3）。

    仅用于把**用户输入**当字面量拼进 LIKE 模式；`=` 等值匹配无需转义。
    """
    out = []
    for ch in str(value or ""):
        if ch in (_LIKE_ESCAPE, "%", "_"):
            out.append(_LIKE_ESCAPE)
        out.append(ch)
    return "".join(out)


def canonical_engine_type(engine_name: str | None) -> str:
    """引擎类型名 → descriptor canonical（atomcode/codearts/codearts-acp/...）。

    ``agent_runtimes.name`` 有线上一段名（本地 worker 上报的 canonical/alias）与云引擎
    四段名 ``engine:template:provider:provider_id``（cloud_worker）两种形态，后者整名
    查 descriptor 恒 miss。一律取首段做 canonical/alias 精确查表：首段相同才归一，仍
    区分 ``codearts`` 与 ``codearts-acp``（不做前缀推断）；空名返回空串，未注册名返回
    首段原名（保留未知实例的真实引擎名，不 fallback 成 opencode 误归类）。
    """
    name = (engine_name or "").strip().lower()
    if not name:
        return ""
    head = name.split(":", 1)[0]
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get(head)
        if d:
            return d.get("canonical") or head
    except Exception as e:  # noqa: BLE001 - 归一失败按首段降级，不阻断读取
        log.debug(f"canonical_engine_type resolve failed name={name}: {e}")
    return head


def engine_type_query_names(value: str | None) -> list[str]:
    """engine_type 过滤值 → 需匹配的 ``agent_runtimes.name`` 集合（canonical + aliases）。

    存储侧是内部引擎名（如 hwcloud），调用方可传展示别名（aishell）——展开到同名
    族的全部名字再 IN 匹配；未注册值原样小写匹配（不猜）。
    """
    name = (value or "").strip().lower()
    if not name:
        return []
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get(name)
        if d:
            names = {d.get("canonical") or name, *(d.get("aliases") or [])}
            return sorted(n for n in names if n)
    except Exception as e:  # noqa: BLE001 - 展开失败按原名过滤
        log.debug(f"engine_type_query_names expand failed value={name}: {e}")
    return [name]


def _events_columns(c) -> set:
    """events 表的列清单（SQLite 走 PRAGMA，MySQL 走 information_schema）。

    历史写法直接 `PRAGMA table_info(events)`：三库 MySQL 下这句原样发给服务端 → 1064，
    整条终态 UPDATE 被 except 吞掉 → 事件永远停在 running（2026-11-16 #9820 实证：
    派发失败后连「标记 failed」都写不进去，UI 一直显示 running/无引擎）。
    """
    global _EVENTS_COLUMNS_CACHE
    if _EVENTS_COLUMNS_CACHE is not None:
        return _EVENTS_COLUMNS_CACHE
    # 探列单一入口（kernel.ddl_safety）：PRAGMA（compat 翻译）+ 裸 MySQL
    # information_schema 回退。原实现自己拼两种方言，PR #2009 I2 收敛。
    from src.kernel.ddl_safety import table_columns

    cols = set(table_columns(c, "events"))
    _EVENTS_COLUMNS_CACHE = cols
    return cols


# ====== Per-repo 锁（从旧 event_processor 迁移）======
# 2026-08-16 事故修复：由 threading.Lock 改为 asyncio.Lock。
# 旧实现在异步事件循环里同步 acquire，同仓库并发消息会死锁整机（feishu-chat-event-loop-deadlock-fix.md）。
_repo_locks = {}
_repo_locks_lock = threading.Lock()


def acquire_repo_lock(repo_key: str) -> asyncio.Lock:
    with _repo_locks_lock:
        if repo_key not in _repo_locks:
            _repo_locks[repo_key] = asyncio.Lock()
        return _repo_locks[repo_key]


def _extract_issue_id_from_text(text: str) -> str:
    """从文本中提取 Issue 编号：只认 ``/issues/N`` 链接。

    裸 ``#N`` 无法区分同号 PR/Issue，``/pulls/N`` 与 ``/merge_requests/N`` 属 PR
    编号空间——未知即不归属，不再默认按 Issue 取号。
    """
    if not text:
        return ""
    import re
    m = re.search(r'/issues/(\d+)', text)
    if m and m.group(1) != "0":
        return f"#{m.group(1)}"
    return ""


def _extract_issue_id_from_link(text: str) -> str:
    """仅从 Issue/PR 链接中提取编号（Issue #1312：裸 #N 不作为归属来源）。"""
    if not text:
        return ""
    import re
    m = re.search(r'/(?:issues|pulls|merge_requests)/(\d+)', text)
    if m and m.group(1) != "0":
        return f"#{m.group(1)}"
    return ""


def _extract_entity_type_from_text(text: str) -> str:
    """从文本中提取实体类型（issue vs pull_request）。

    根据 URL 路径区分：/issues/N → "issue"，/pulls/N 或 /merge_requests/N → "pull_request"。
    仅 #N 格式（无 URL 路径）返回 ""（未知，不归属任何实体）。
    """
    if not text:
        return ""
    import re
    m = re.search(r'/issues/(\d+)', text)
    if m:
        return "issue"
    m = re.search(r'/(?:pulls|merge_requests)/(\d+)', text)
    if m:
        return "pull_request"
    return ""


# ===== Issue #4339：payload 字节守卫（写入口）======
# events.payload 已升 MEDIUMTEXT（上限 16,777,215 字节），同表 agent_logs/result 同理。
# 此前列是 TEXT(65,535)：超长 issue/PR 事件 payload 在 MySQL 非严格 sql_mode 下被
# **静默截断**成半截 JSON（生产 seq 107279/107291 均恰好 65,535 字节且 JSON_VALID=0），
# payload_view_from_json 解析失败后整份 payload 视图降级为空 —— 静默数据丢失。
# 这里在 INSERT 之前按后端上限显式判定：超限 ERROR + 拒绝写入（返回 0，走既有失败/
# 幂等分支），**绝不写截断值**；>1MB 打 WARNING 观察 payload 增长趋势。
_MEDIUMTEXT_MAX_BYTES = 16_777_215
_PAYLOAD_WARN_BYTES = 1_048_576


def payload_size_exceeded(payload_bytes: int) -> bool:
    """payload 字节数是否超过 MEDIUMTEXT 上限（纯判定，无副作用、不打日志）。

    Issue #4339 R1：events 有两个写入口（本模块 `_insert_event_row` 与
    `event_pipeline` 去重快路径的裸 INSERT），两处都必须调同一份判定；缺一处
    就有超限 payload 被 MySQL 非严格 `sql_mode` 静默截断。
    """
    return payload_bytes > _MEDIUMTEXT_MAX_BYTES


def payload_size_guard(payload_bytes: int, event_type: str, repo_key: str,
                       issue_id: str) -> bool:
    """payload 字节数守卫：超 MEDIUMTEXT 上限 → ERROR 并拒绝写入（返回 False）。

    告警前缀固定为 `event payload too large` / `event payload large`，可与
    `event payload view: parse failed`（截断坏行的现象告警）分别 grep。
    拒绝写入而非截断：截断产生不可恢复的坏行，代价远高于「本次事件写失败」。

    调用方约定（Issue #4339 R2）：返回 False 时必须 fail-closed —— 不写事件行、
    不派发任务，落 `event_skipped`（reason=`event_payload_rejected`）留痕。
    """
    if payload_size_exceeded(payload_bytes):
        log.error(
            f"event payload too large, INSERT rejected (never truncated): "
            f"bytes={payload_bytes} limit={_MEDIUMTEXT_MAX_BYTES} "
            f"event_type={event_type} repo={repo_key} issue={issue_id}")
        return False
    if payload_bytes > _PAYLOAD_WARN_BYTES:
        log.warning(
            f"event payload large: bytes={payload_bytes} "
            f"event_type={event_type} repo={repo_key} issue={issue_id}")
    return True


def _register_pr_review_dedupe_keys(c, repo_key: str, payload, event_seq: int) -> None:
    """把事件 payload 里的 PR 审查去重键登记进独立账本表（Issue #7083）。

    与事件行同一事务写入：查询按 ``(repo_key, dedupe_hash)`` 等值 + 时间窗命中，
    并从 events 读 status。主键含 event_seq 保留**事件粒度**——多场景 fan-out
    事件继承共享 payload 的同一批键，每个事件各留一行；查询返回窗口内同键全部
    行，恢复旧实现「任一事件活跃/已完成即阻断」，避免只留最新一行丢掉较早
    running 事件而重复派发。同一 (键, 事件) 重入幂等。payload 无该字段（非 PR
    派发事件）时为 no-op。账本写失败不得阻断事件落库。
    """
    if not event_seq or not isinstance(payload, dict):
        return
    keys = payload.get("_pr_review_dedupe_keys")
    if not isinstance(keys, dict) or not keys:
        return
    token = str(payload.get("_pr_review_dedupe_claim_token") or "")
    now = _utc_now_str()
    try:
        for key in {str(v) for v in keys.values() if str(v or "")}:
            c.execute(
                "INSERT INTO grape_t_pr_review_dedupe_keys "
                "(repo_key, dedupe_hash, dedupe_key, event_seq, claim_token, created_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(repo_key, dedupe_hash, event_seq) DO UPDATE SET "
                "dedupe_key=excluded.dedupe_key, claim_token=excluded.claim_token, "
                "created_at=excluded.created_at",
                (repo_key, _pr_review_dedupe_hash(key), key, int(event_seq), token, now))
    except Exception as e:  # noqa: BLE001 - 账本故障 fail-open，不阻断事件落库
        log.warning(f"PR review dedupe keys register failed repo={repo_key} seq={event_seq}: {e}")


def _resolve_org_id_before_lock(repo_key: str) -> str | None:
    """在取 runtime 域锁之前解析组织 id（内部要取进程主锁，不能与域锁嵌套）。

    失败返回 ``None`` 并记 warning，由调用方按既有写入失败语义返回 0，不向调用方
    抛出锁外解析引入的新异常。
    """
    try:
        from src.domains.mgmt.public import get_org_id_by_repo_key
        return get_org_id_by_repo_key(repo_key)
    except Exception as e:  # noqa: BLE001 - 保持 append_* 既有「异常返回 0」契约
        log.warning(f"resolve org_id before event lock failed repo={repo_key}: {e}")
        return None


def _insert_event_row(c, repo_key: str, event_type: str, title: str, issue_id: str,
                      agent_type: str, source: str, actor: str, summary: str,
                      payload: dict, status: str, result: str, scene_id: str,
                      entity_type: str, idempotency_key: str,
                      completed_at: str, org_id: str, skill: str = "") -> int:
    """在调用方已持 db_lock/事务内 INSERT 一条事件，返回 seq（失败返回 0）。

    不 commit：由调用方统一提交，便于排队幂等「查重 + 插入」在同一事务内原子完成
    （Issue #1667 审查修复②）。

    ``org_id`` 必填：调用方必须在持有 runtime 域锁**之前**解析并传入——
    ``get_org_id_by_repo_key`` 要取进程主锁，在 runtime 域锁内取它会把两把锁的获取
    顺序倒置成 runtime→主锁，与主锁→runtime（主锁内写事件）的路径构成死锁环。

    ``skill`` 在入队/派发建立事件时即落 events.skill，使 queued/dispatched 阶段
    的事件 list/detail 顶层 skill 与派发快照同值；缺省空串。
    """
    if org_id is None:
        raise ValueError("org_id must be resolved before acquiring the runtime lock")
    _org_id = org_id
    _payload_json = json.dumps(payload or {})
    # Issue #4339：超 MEDIUMTEXT 上限直接拒绝（返回 0 = 既有写入失败语义），绝不截断落库。
    if not payload_size_guard(len(_payload_json.encode("utf-8")),
                              event_type, repo_key, issue_id):
        return 0
    # 幂等键只在该键存在时入列；幂等/非幂等 INSERT 共享同一列/值构造，避免列清单分叉。
    _cols = ["repo_key", "issue_id", "event_type", "source", "agent_type", "title",
             "actor", "summary", "payload", "status", "result", "scene_id",
             "entity_type", "org_id"]
    _vals = [repo_key, issue_id, event_type, source, agent_type, title, actor,
             summary, _payload_json, status, result, scene_id, entity_type, _org_id]
    if idempotency_key:
        _cols.append("idempotency_key")
        _vals.append(idempotency_key)
    _cols.extend(("completed_at", "skill"))
    _vals.extend((completed_at, skill or ""))
    c.execute(
        f"INSERT INTO events ({', '.join(_cols)}) "
        f"VALUES ({', '.join(['?'] * len(_cols))})",
        tuple(_vals))
    _seq = c.lastrowid
    # 验证行确实写入（防止 WAL 并发写入冲突时 lastrowid 返回旧值）
    c.execute("SELECT seq FROM events WHERE seq=?", (_seq,))
    if not c.fetchone():
        log.warning(f"Event store FAILED: INSERT returned lastrowid={_seq} but row not found "
                    f"(WAL conflict?), repo={repo_key}, type={event_type}")
        return 0
    _register_pr_review_dedupe_keys(c, repo_key, payload, _seq)
    return _seq


def _existing_seq_for_idempotency(repo_key: str, idempotency_key: str) -> int:
    """幂等键撞唯一索引 → 返回已存在事件 seq 的负值；否则 0。"""
    if not idempotency_key:
        return 0
    _existing = find_event_by_idempotency_key(repo_key, idempotency_key)
    if _existing:
        return -int(_existing["seq"])
    return 0


def next_replay_idempotency_key(repo_key: str, base_key: str, occupied_seq: int) -> str:
    """Issue #2741：为终态旧事件派生可用的重派幂等键。

    沿用 #2248 的 `-fr-<seq>` 约定，被占用时递增序号；基键按 1-128 位约束截断，
    保持 `(repo_key, idempotency_key)` 唯一索引与键命名规范不变。
    """
    _base = (base_key or "").strip()
    _seq = int(occupied_seq or 0)
    _round = 1
    while _round < 1000:
        _suffix = f"-fr-{_seq}" if _round == 1 else f"-fr-{_seq}-{_round}"
        _candidate = _base[:128 - len(_suffix)] + _suffix
        if not find_event_by_idempotency_key(repo_key, _candidate):
            return _candidate
        _round += 1
    import time as _time
    return (_base[:100] + f"-fr-{int(_time.time() * 1000)}")[:128]


def find_event_by_seq(repo_key: str, seq: int) -> dict | None:
    """Issue #2741：按 seq 读取单条事件（重派链 superseded_by_seq 解析用）。"""
    if not repo_key or not seq:
        return None
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, issue_id, event_type, agent_type, title, status, created_at,"
                " completed_at, payload, idempotency_key, scene_id FROM events"
                " WHERE repo_key=? AND seq=? LIMIT 1",
                (repo_key, int(seq)))
            row = c.fetchone()
        if not row:
            return None
        return {"seq": row[0], "issue_id": row[1] or "", "event_type": row[2] or "",
                "agent_type": row[3] or "", "title": row[4] or "", "status": row[5] or "",
                "created_at": row[6] or "", "completed_at": row[7] or "",
                "payload": row[8] or "", "idempotency_key": row[9] or "",
                "scene_id": row[10] or ""}
    except Exception as e:
        log.warning(f"find_event_by_seq failed seq={seq}: {e}")
        return None


def read_event_failure(repo_key: str, seq: int) -> dict:
    """Issue #7247：按 seq 读取事件的失败终态与结构化 failure_info。

    A2A 派发异常分支需要在响应里回显已落库事件的 seq 与 failure_info；
    事件写入由 `_fail_event` 完成，这里只读回，不改任何状态。老库可能没有
    failure_info 列（Issue #3433 前），此时只返回 status/result。
    """
    if not repo_key or not seq:
        return {}
    try:
        with db_lock:
            c = db.cursor()
            _has_fi = _events_column_exists(c, "failure_info")
            _has_node = _events_column_exists(c, "failed_node")
            _cols = ("status, result"
                     + (", failure_info" if _has_fi else "")
                     + (", failed_node" if _has_node else ""))
            c.execute(
                f"SELECT {_cols} FROM events WHERE repo_key=? AND seq=? LIMIT 1",
                (repo_key, int(seq)))
            row = c.fetchone()
        if not row:
            return {}
        info = {}
        _idx = 2
        if _has_fi and len(row) > _idx and row[_idx]:
            try:
                info = parse_failure_info(row[_idx]) or {}
            except Exception as _pe:
                log.warning(f"read_event_failure parse failed seq={seq}: {_pe}")
        _idx += 1 if _has_fi else 0
        _failed_node = (row[_idx] if _has_node and len(row) > _idx else "") or ""
        return {"status": row[0] or "", "result": row[1] or "",
                "failed_node": str(_failed_node),
                "failure_info": info if isinstance(info, dict) else {}}
    except Exception as e:
        log.warning(f"read_event_failure failed seq={seq}: {e}")
        return {}


def mark_event_superseded(seq: int, superseded_by_seq: int = 0, reason: str = "",
                          allow_active: bool = False, force: bool = False) -> bool:
    """Issue #2741：把终态旧事件标记为 superseded，并记录重派去向留痕。

    - 仅在当前 status 为 failed / cancelled / superseded 时迁移，避免覆盖成功事件；
    - ``allow_active=True`` 时也允许 active 状态（queued/running/dispatched）被 supersede；
    - payload 写入 `superseded_by_seq` / `superseded_at` / `superseded_reason`；
    - status 迁移复用 `update_event_status`，从而释放守卫并在需要时补派排队事件。
    """
    if not seq:
        return False
    from datetime import datetime, timezone as _tz
    _now = datetime.now(_tz.utc).isoformat()
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status, result, payload FROM events WHERE seq=?", (seq,))
            row = c.fetchone()
            if not row:
                return False
            if not is_replayable_status(row[0], force=force) and not (
                    allow_active and str(row[0] or "") in A2A_ACTIVE_EVENT_STATUSES):
                log.info(f"Event {seq}: status={row[0]} not replayable, skip superseded")
                return False
            try:
                _payload = json.loads(row[2] or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            if superseded_by_seq:
                _payload["superseded_by_seq"] = int(superseded_by_seq)
            _payload["superseded_at"] = _now
            if reason:
                _payload["superseded_reason"] = reason[:200]
            _note = f"[superseded] by seq {int(superseded_by_seq or 0)}"
            if reason:
                _note += f": {reason[:100]}"
            _cur_result = (row[1] or "").strip()
            _result = f"{_note} | {_cur_result}" if _cur_result else _note
            c.execute("UPDATE events SET payload=?, result=? WHERE seq=?",
                      (json.dumps(_payload), _result[:200], seq))
            db.commit()
    except Exception as e:
        log.warning(f"mark_event_superseded prepare failed seq={seq}: {e}")
        return False
    update_event_status(seq, "superseded")
    log.info(f"mark_event_superseded: seq={seq} superseded_by={int(superseded_by_seq or 0)} "
             f"old_status={row[0]} force={force} allow_active={allow_active}")
    return True


# Issue #6892：issue 节点以 ``agent_type='issue'`` 标识；在途态占执行位。
INFLIGHT_ISSUE_NODE_STATUSES = ("running", "dispatched", "queued")
# 收口覆盖在途态（可能悬挂）与异常终止态（旧节点已结束但仍作为同单节点残留）。
# completed 是成功终态，不在此列。
_HANDOFF_CLOSEABLE_STATUSES = INFLIGHT_ISSUE_NODE_STATUSES + (
    "failed", "cancelled", "skipped")
_ISSUE_NODE_AGENT = "issue"


def release_event_guard_on_cursor(c, repo_key: str, issue_id: str,
                                  agent_type: str, seq: int) -> None:
    """在调用方持有的游标/事务内释放阶段守卫；调用方负责 commit。"""
    c.execute(
        "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
        "AND agent_type=? AND seq=?",
        (repo_key, issue_id, agent_type, seq))


def close_inflight_events_for_handoff_on_cursor(
        c, repo_key: str, issue_id: str, *, target_scene_id: str = "",
        source_scene_id: str = "", target_node: str = "",
        reason: str = "", exclude_seqs=(),
        superseded_by_seq: int = 0) -> list:
    """在调用方事务内把原场景在途 issue 节点迁到 ``superseded``，返回回滚快照。

    调用方负责 ``commit``/``rollback``：本函数抛出的异常由调用方回滚整个事务，
    满足「收口失败则移交整体回滚，不半途提交」。只处理 ``agent_type='issue'`` 的
    节点——跨流水线重复的正是同单 issue 节点；completed 不覆盖。

    场景范围：跳过 ``target_scene_id``；``source_scene_id`` 非空时限定该场景，
    历史行 scene 为空视为源场景。事件迁移的同时释放阶段守卫，不触发排队 drain。
    返回每个被收口事件的原始字段快照，供派发失败时精确还原。
    """
    _issue = issue_id or "#0"
    _exclude = set()
    for _s in (exclude_seqs or ()):
        try:
            _exclude.add(int(_s))
        except (TypeError, ValueError):
            continue
    _source = str(source_scene_id or "").strip()
    _target = str(target_scene_id or "").strip()
    _node = str(target_node or "").strip()
    _now = utc_now_iso()
    _status_ph = ",".join("?" for _ in _HANDOFF_CLOSEABLE_STATUSES)
    c.execute(
        "SELECT seq, status, scene_id, agent_type, payload, result, completed_at "
        "FROM events "
        f"WHERE repo_key=? AND issue_id=? AND agent_type=? "
        f"AND status IN ({_status_ph}) ORDER BY seq ASC",
        (repo_key, _issue, _ISSUE_NODE_AGENT, *_HANDOFF_CLOSEABLE_STATUSES))
    snapshots: list = []
    for seq, status, scene_id, agent_type, payload_raw, result_raw, completed_at in (
            c.fetchall() or []):
        _seq = int(seq or 0)
        if _seq <= 0 or _seq in _exclude:
            continue
        _scene = str(scene_id or "").strip()
        if _target and _scene == _target:
            continue
        if _source and _scene and _scene != _source:
            continue
        try:
            _payload = json.loads(payload_raw or "{}")
        except Exception:
            _payload = {}
        if not isinstance(_payload, dict):
            _payload = {}
        _from_status = str(status or "")
        _payload.update({
            "handed_off": True,
            "handed_off_to_scene": _target,
            "handed_off_to_node": _node,
            "handed_off_at": _now,
            "handed_off_from_status": _from_status,
        })
        if reason:
            _payload["handed_off_reason"] = reason[:200]
        _note = (f"[handed_off] cross-pipeline → {_target}/{_node}"
                 + (f": {reason[:100]}" if reason else ""))
        c.execute(
            "UPDATE events SET status='superseded', payload=?, result=?, "
            "completed_at=CASE WHEN completed_at IS NULL OR completed_at='' "
            "THEN ? ELSE completed_at END WHERE seq=?",
            (json.dumps(_payload), _note[:200], _now, _seq))
        release_event_guard_on_cursor(c, repo_key, _issue, str(agent_type or ""), _seq)
        snapshots.append({
            "seq": _seq, "repo_key": repo_key, "issue_id": _issue,
            "agent_type": str(agent_type or ""), "status": _from_status,
            "payload": payload_raw or "{}", "result": result_raw or "",
            "completed_at": completed_at or "",
        })
    if snapshots and superseded_by_seq:
        stamp_superseded_by_seq_on_cursor(
            c, [s["seq"] for s in snapshots], superseded_by_seq)
    return snapshots


def reopen_handed_off_events(snapshots) -> list:
    """派发失败时还原被收口的源节点（补偿回滚）。

    仅还原仍为 ``superseded`` 的行，避免覆盖移交后由其他路径改写的状态；
    在途节点重新占用阶段守卫，使同单在途互斥重新看到它。失败不抛出，
    返回已还原 seq 列表。
    """
    snapshots = [s for s in (snapshots or [])
                 if isinstance(s, dict) and int(s.get("seq") or 0) > 0]
    if not snapshots:
        return []
    restored: list = []
    try:
        with db_lock:
            c = db.cursor()
            for snap in snapshots:
                seq = int(snap.get("seq") or 0)
                c.execute("SELECT status FROM events WHERE seq=?", (seq,))
                row = c.fetchone()
                if not row or str(row[0] or "") != "superseded":
                    continue
                _status = str(snap.get("status") or "running")
                c.execute(
                    "UPDATE events SET status=?, payload=?, result=?, completed_at=? "
                    "WHERE seq=? AND status='superseded'",
                    (_status, snap.get("payload") or "{}",
                     snap.get("result") or "", snap.get("completed_at") or "", seq))
                if _status in INFLIGHT_ISSUE_NODE_STATUSES:
                    c.execute(
                        "INSERT OR IGNORE INTO event_active_guard "
                        "(repo_key, issue_id, agent_type, seq, created_at) "
                        "VALUES (?,?,?,?,?)",
                        (snap.get("repo_key") or "", snap.get("issue_id") or "#0",
                         snap.get("agent_type") or "", seq, _utc_now_str()))
                restored.append(seq)
            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        log.warning(f"reopen_handed_off_events failed: {e}")
        return []
    return restored


def _coerce_event_payload(payload) -> dict:
    """事件 payload 归一为 dict（JSON 字符串解析）；不可解析返回空 dict。"""
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str) and payload.strip():
        try:
            parsed = json.loads(payload)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def find_inflight_issue_node(repo_key: str, issue_id: str,
                             exclude_seq: int = 0,
                             agent_type: str = _ISSUE_NODE_AGENT) -> dict:
    """同单在途节点（Issue 粒度，跨场景），最近一条。

    ``agent_type`` 默认 ``issue``（#6892 同单 issue 节点互斥）；编码在途互斥传
    ``coding``，复用同一查询与在途态口径（running/dispatched/queued）。

    返回 ``{seq, status, scene_id, created_at, event_type, pr_number}``；无在途或
    查询失败返回 ``{}``。``pr_number`` 取自事件 payload，供在途提示推导 PR 维度
    开发分支（``feat/issue-N-pr-P``）。``exclude_seq`` 排除同一事件的重派/续跑
    重入。读写同一 ``db``／``db_lock`` 原语，确保与同文件其他读写看到同一连接上
    的未提交写。
    """
    _issue = issue_id or "#0"
    _agent = str(agent_type or "").strip() or _ISSUE_NODE_AGENT
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    _ph = ",".join("?" for _ in INFLIGHT_ISSUE_NODE_STATUSES)
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, status, scene_id, created_at, event_type, payload "
                "FROM events "
                f"WHERE repo_key=? AND issue_id=? AND agent_type=? "
                f"AND status IN ({_ph}) ORDER BY seq DESC LIMIT 20",
                (repo_key, _issue, _agent, *INFLIGHT_ISSUE_NODE_STATUSES))
            rows = c.fetchall() or []
        for seq, status, scene_id, created_at, event_type, payload in rows:
            _seq = int(seq or 0)
            if _seq <= 0 or (_exclude and _seq == _exclude):
                continue
            return {"seq": _seq, "status": status or "",
                    "scene_id": scene_id or "",
                    "created_at": created_at or "",
                    "event_type": event_type or "",
                    "pr_number": _payload_pr_number(_coerce_event_payload(payload))}
        return {}
    except Exception as e:
        log.warning(f"find_inflight_issue_node failed repo={repo_key} "
                    f"issue={_issue}: {e}")
        return {}


def is_live_event_seq(repo_key: str, seq) -> bool:
    """``seq`` 是否为该仓 events 表（live 域）的真实事件序号（Issue #6072）。

    跨段引用 seq 必须落在仓库实时事件序列上；archive 档案段另属一个域
    （``seq_source=archive``，见 issues pipeline），其序号在 live events 表里
    查不到。调用方据此把非 live 序号归一，避免把 380xx（archive）与 173xxx
    （live）混写进同一台账引用导致无法对齐。
    """
    try:
        seq_int = int(seq)
    except (TypeError, ValueError):
        return False
    if seq_int <= 0 or not repo_key:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT 1 FROM events WHERE repo_key=? AND seq=? LIMIT 1",
                      (repo_key, seq_int))
            return c.fetchone() is not None
    except Exception as e:  # noqa: BLE001 - 查询失败按非 live（不阻断派发）
        log.warning(f"is_live_event_seq check failed repo={repo_key} seq={seq}: {e}")
        return False


def normalize_task_event_seq(repo_key: str, event_seq) -> tuple:
    """把任务待落库的 ``event_seq`` 收敛到本部署 live 序号域（Issue #6617）。

    返回 ``(存储值, 原值, 拒绝原因)``：live 序号原样返回；非 live 序号返回
    ``(0, 原整数, "non_live_event_seq")``，由写入方另存原值并标记域混用。
    空值/0/非法形态不参与校验，沿用既有语义（0 表示无关联事件）。
    """
    if event_seq in (None, ""):
        return event_seq, None, ""
    try:
        seq_int = int(event_seq)
    except (TypeError, ValueError):
        return event_seq, None, ""
    if seq_int <= 0:
        return event_seq, None, ""
    if is_live_event_seq(repo_key, seq_int):
        return seq_int, None, ""
    return 0, seq_int, "non_live_event_seq"


def _retry_replay_key(repo_key: str, idempotency_key: str, payload,
                      replay_round: int, *, max_rounds: int = 5) -> tuple[str, int, bool]:
    """Issue #2741：撞可重放键时派生新键并回填 payload。

    ``find_event_by_idempotency_key`` 的命中事件为 failed/cancelled/superseded
    且未超重试上限时，返回 ``(新键, 新轮次, True)``；否则原样返回 ``(键, 轮次, False)``。
    调用方在 True 时 rollback/continue 重试，保证两处入口共用同一键派生规则。
    """
    _hit = find_event_by_idempotency_key(repo_key, idempotency_key)
    if not (_hit and is_replayable_status(_hit.get("status")) and replay_round < max_rounds):
        return idempotency_key, replay_round, False
    replay_round += 1
    idempotency_key = next_replay_idempotency_key(
        repo_key, idempotency_key, int(_hit.get("seq") or 0))
    if isinstance(payload, dict):
        payload["idempotency_key"] = idempotency_key
    return idempotency_key, replay_round, True


def _apply_dispatch_receipt(payload: dict, state: str, *, issue: str = "",
                            target_node: str = "", event_seq: int = 0,
                            error_class: str = "", reason: str = "") -> dict:
    """Issue #6583：给 A2A 事件 payload 写入/推进派发回执。

    每次推进都向 ``history`` 追加一条带真实 event seq 的流转记录，覆盖不覆盖
    当前状态都能回看过程（accepted → dispatched → picked → started / failed）。
    """
    if not isinstance(payload, dict) or not state:
        return payload
    try:
        from src.domains.runtime.pipeline.dispatch_closure import (
            DISPATCH_RECEIPT_PAYLOAD_KEY, build_dispatch_receipt)
        from datetime import datetime, timezone
        _now = datetime.now(timezone.utc).isoformat()
        _prev = payload.get(DISPATCH_RECEIPT_PAYLOAD_KEY)
        _history = _prev.get("history") if isinstance(_prev, dict) else None
        _history = list(_history) if isinstance(_history, list) else []
        _receipt = build_dispatch_receipt(
            state, issue=issue, target_node=target_node, event_seq=event_seq,
            error_class=error_class, reason=reason, at=_now)
        _entry = {"state": _receipt["state"], "at": _now,
                  "event_seq": _receipt["event_seq"]}
        if _receipt.get("error_class"):
            _entry["error_class"] = _receipt["error_class"]
        if not _history or _history[-1].get("state") != _entry["state"] or \
                _history[-1].get("event_seq") != _entry["event_seq"]:
            _history.append(_entry)
        _receipt["history"] = _history[-20:]
        payload[DISPATCH_RECEIPT_PAYLOAD_KEY] = _receipt
    except Exception as e:  # noqa: BLE001 - 回执失败不得阻断事件落库
        log.warning(f"dispatch receipt apply failed state={state} seq={event_seq}: {e}")
    return payload


def _receipt_state_for_status(status: str) -> str:
    from src.domains.runtime.pipeline.dispatch_closure import (
        RECEIPT_DISPATCHED, RECEIPT_PICKED, RECEIPT_STARTED, RECEIPT_FAILED)
    return {
        "dispatched": RECEIPT_DISPATCHED,
        "picked": RECEIPT_PICKED,
        "running": RECEIPT_STARTED,
        "failed": RECEIPT_FAILED,
    }.get(str(status or ""), "")


def _sync_dispatch_receipt_cursor(c, seq: int, status: str, *,
                                  result: str = "", failure_info: dict = None):
    """在既有事务内按终态/派发态推进回执；非 A2A 事件或读失败静默跳过。"""
    try:
        if not seq:
            return
        row = c.execute(
            "SELECT event_type, issue_id, agent_type, payload FROM events WHERE seq=?",
            (int(seq),)).fetchone()
        if not row:
            return
        event_type = str(row[0] or "")
        if event_type not in ("a2a_event", "cross_scene_handoff"):
            return
        payload = {}
        if row[3]:
            try:
                payload = json.loads(row[3])
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        from src.domains.runtime.pipeline.dispatch_closure import (
            RECEIPT_FAILED, classify_dispatch_failure_layer, is_infra_failure)
        state = _receipt_state_for_status(status)
        if not state:
            return
        error_class = ""
        reason = ""
        if state == RECEIPT_FAILED:
            _fi = failure_info if isinstance(failure_info, dict) else {}
            _layer = classify_dispatch_failure_layer(
                exit_code=_fi.get("exit_code"), error_text=result,
                failure_info=_fi)
            if is_infra_failure(_layer):
                # 与 transient_retry 统一 infra 编码，避免回执/重试队列口径分裂。
                try:
                    from src.domains.runtime.engine.transient_retry import INFRA
                    error_class = INFRA
                except Exception:
                    error_class = _layer.get("layer") or ""
            else:
                error_class = (_fi.get("error_class") or _layer.get("detail")
                               or _layer.get("layer") or "")
            reason = result or _fi.get("message") or _fi.get("reason") or ""
        _apply_dispatch_receipt(
            payload, state, issue=str(row[1] or ""), target_node=str(row[2] or ""),
            event_seq=int(seq), error_class=error_class, reason=str(reason))
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(payload, ensure_ascii=False), int(seq)))
    except Exception as e:  # noqa: BLE001 - 回执推进失败不影响主状态写
        log.warning(f"dispatch receipt sync failed seq={seq} status={status}: {e}")


def record_dispatch_receipt(seq, states, *, issue: str = "", target_node: str = "",
                            error_class: str = "", reason: str = ""):
    """按事件 seq 推进派发回执（供派发/认领链路在状态写入之外调用）。

    ``states`` 可为单个状态或状态序列；一次事务内顺序追加，避免多次持锁。
    事件不存在或非 A2A 事件时静默跳过。
    """
    try:
        seq = int(seq or 0)
    except (TypeError, ValueError):
        return
    if not seq:
        return
    _states = [states] if isinstance(states, str) else list(states or [])
    _states = [s for s in _states if s]
    if not _states:
        return
    try:
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT event_type, issue_id, agent_type, payload FROM events WHERE seq=?",
                (seq,)).fetchone()
            if not row:
                return
            if str(row[0] or "") not in ("a2a_event", "cross_scene_handoff"):
                return
            try:
                payload = json.loads(row[3]) if row[3] else {}
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            _issue = issue or str(row[1] or "")
            _node = target_node or str(row[2] or "")
            for _state in _states:
                _apply_dispatch_receipt(
                    payload, _state, issue=_issue, target_node=_node,
                    event_seq=seq, error_class=error_class, reason=reason)
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(payload, ensure_ascii=False), seq))
            db.commit()
    except Exception as e:  # noqa: BLE001 - 回执推进失败不影响主状态写
        log.warning(f"dispatch receipt record failed seq={seq} states={_states}: {e}")


def append_event(repo_key: str, event_type: str, title: str = "",
                 issue_id: str = "", agent_type: str = "", source: str = "gitcode",
                 actor: str = "", summary: str = "",
                 payload: dict = None, status: str = "completed",
                 result: str = "", scene_id: str = "",
                 entity_type: str = "", idempotency_key: str = "",
                 completed_at: str = "", on_insert=None, skill: str = "") -> int:
    """写入事件到 events 表，返回 seq。result 为 Agent 答复结论（纯文本）。

    Issue #1497：终态 status（completed/failed/cancelled/timeout）INSERT 时
    同事务写 completed_at（终态⇔completed_at 非空不变量）——本函数是 a2a 派发、
    跨流水线交接、订阅、admin 审计、技能解析失败等直写终态入口的统一收口点；
    调用方显式传入 completed_at 时优先使用。非终态 status 不写。

    issue_id：传入为空时仅信任结构化来源（payload 的 issue_number / issue 对象 /
    链接），裸 #N 不再解析；无法解析时写空串表示"无关联"（Issue #1312）。
    scene_id: PR 订阅等场景级事件持久化场景ID，空字符串表示无关联场景。
    entity_type: 实体类型（"issue" / "pull_request"），区分编号相同的 issue 与 PR。
    idempotency_key: A2A 幂等键（Issue #544 L2）。非空时写入列并受
    (repo_key, idempotency_key) 唯一索引约束；撞键时返回已存在事件 seq 的负值
    （调用方据此走"返回已有事件"分支），异常仍返回 0。
    on_insert: 可选 ``(cursor, seq)`` 回调，在本行 INSERT 之后、``commit`` 之前
    于同一事务内执行；抛异常则整个事务回滚（跨流水线移交的原子收口依赖此语义）。
    skill: 入队/派发期已解析的技能名，落 events.skill 供事件 list/detail 直接展示；
    缺省空串。
    """
    # 兜底解析 issue_id
    if not issue_id:
        if isinstance(payload, dict):
            # A2A 用 issue_number 字段，或 issue/pull_request 对象
            num = payload.get("issue_number", "")
            if not num:
                for key in ("issue", "pull_request", "merge_request"):
                    obj = payload.get(key)
                    if isinstance(obj, dict):
                        num = obj.get("number", obj.get("iid", ""))
                        if num:
                            break
            if num:
                _num = str(num).lstrip("#")
                # Issue #3055：ident（gitee IK*）同样兜底为 #<ident>；0 占位仍不兜底
                if is_actionable_issue_number(_num):
                    issue_id = f"#{normalize_issue_ident(_num)}"
        if not issue_id:
            issue_id = _extract_issue_id_from_link(result) or _extract_issue_id_from_link(summary) \
                or _extract_issue_id_from_link(title)
    # Issue #6563：a2a_event / cross_scene_handoff 的「移交来源 → 交办目标」
    # 身份字段在落库收口统一补写，title/summary/target 的口径不依赖调用方各自拼装。
    if event_type in ("a2a_event", "cross_scene_handoff"):
        from src.domains.runtime.a2a_event_identity import annotate_a2a_identity
        payload = annotate_a2a_identity(payload, agent_type, repo_key=repo_key)
    # Issue #5108：A2A 事件记录 context 生成时点，供事件详情回显双 sha 的「生成时点」
    # 溯源（派发时 context 可能已被对齐重写，原始生成时点必须以落库时点为准）。
    if (event_type == "a2a_event" and isinstance(payload, dict)
            and str(payload.get("context") or "").strip()
            and not str(payload.get("context_generated_at") or "").strip()):
        from datetime import datetime, timezone as _tz_5108
        payload["context_generated_at"] = datetime.now(_tz_5108.utc).isoformat()
    _seq = 0
    # Issue #1497：终态 INSERT 同事务写 completed_at（已有非空值由调用方显式传入保留）
    if status in ("completed", "failed", "cancelled", "timeout") and not completed_at:
        completed_at = utc_now_iso()
    _org_id_pre = _resolve_org_id_before_lock(repo_key)
    if _org_id_pre is None:
        return 0
    with db_lock:
        _replay_round = 0
        while True:
            c = db.cursor()
            try:
                _seq = _insert_event_row(
                    c, repo_key, event_type, title, issue_id, agent_type, source, actor,
                    summary, payload, status, result, scene_id, entity_type,
                    idempotency_key, completed_at, org_id=_org_id_pre,
                    skill=skill)
                if _seq:
                    # Issue #6583：回执幂等键必须用真实 event seq，落盘后同事务补写。
                    if (event_type in ("a2a_event", "cross_scene_handoff")
                            and isinstance(payload, dict)):
                        # Issue #6583：创建只写 accepted。started 由认领/运行态推进，
                        # 否则以 running 创建会把回执历史写成 started→dispatched→…，
                        # 与 accepted→dispatched→picked→started 的约定顺序倒置。
                        from src.domains.runtime.pipeline.dispatch_closure import (
                            RECEIPT_ACCEPTED)
                        _apply_dispatch_receipt(
                            payload, RECEIPT_ACCEPTED, issue=issue_id,
                            target_node=agent_type, event_seq=_seq)
                        c.execute("UPDATE events SET payload=? WHERE seq=?",
                                  (json.dumps(payload, ensure_ascii=False), _seq))
                    if on_insert is not None:
                        on_insert(c, _seq)
                    db.commit()
                    break
                # Issue #2741：WAL 校验失败（行未写入）返回 0，按 status 分流重试。
                idempotency_key, _replay_round, _retried = _retry_replay_key(
                    repo_key, idempotency_key, payload, _replay_round)
                if _retried:
                    db.rollback()
                    continue
                db.rollback()
                return _existing_seq_for_idempotency(repo_key, idempotency_key)
            except Exception as e:
                log.warning(f"Failed to store event: {e}")
                # Issue #2741：真实唯一键冲突在 INSERT 处抛 IntegrityError 落到此处。
                # 旧事件为 failed/cancelled/superseded 时派生新键重试（唯一索引不变）；
                # 否则按 #544 L2 返回已存在事件 seq 的负值（调用方转"返回已有事件"）。
                try:
                    db.rollback()
                except Exception:
                    pass
                idempotency_key, _replay_round, _retried = _retry_replay_key(
                    repo_key, idempotency_key, payload, _replay_round)
                if _retried:
                    continue
                _existing = _existing_seq_for_idempotency(repo_key, idempotency_key)
                if _existing:
                    return _existing
                return 0
        payload_keys = list((payload or {}).keys())
        log.info(f"Event stored: seq={_seq}, repo={repo_key}, type={event_type}, "
                 f"agent={agent_type}, issue={issue_id}, actor={actor}, source={source}, "
                 f"status={status}, result={result[:80]}, payload_keys={payload_keys}")
    # WAL checkpoint 在 db_lock 释放后执行（避免阻塞其他需要 db_lock 的操作）
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception:
        pass
    return _seq


def append_queued_a2a_event(repo_key: str, *, issue_id: str, agent_type: str,
                            title: str, summary: str, payload: dict,
                            context_key: str, idempotency_key: str = "",
                            skill: str = "") -> int:
    """原子写入排队 A2A 事件（Issue #1667 审查修复②：queue 幂等原子化）。

    在**同一 db_lock/事务**内完成「同上下文已排队 → 复用」与「插入新排队行」：
    - 返回 >0：新插入的排队事件 seq；
    - 返回 <0：同上下文已有排队事件，值为 `-existing_seq`（调用方复用，不重复派发）；
    - 返回 0：写入失败。

    并发同一 context_key 的 queue 请求只会插入一行（先前查后写在锁内串行化）；
    显式 idempotency_key 撞唯一索引时同样回落为已存在 seq 的负值。
    """
    from src.domains.runtime.a2a_event_identity import annotate_a2a_identity
    _payload = annotate_a2a_identity(payload, agent_type, repo_key=repo_key)
    _qmeta = _payload.get("_a2a_queue")
    if not isinstance(_qmeta, dict):
        _qmeta = {}
    _qmeta["context_key"] = context_key
    _payload["_a2a_queue"] = _qmeta
    _org_id_pre = _resolve_org_id_before_lock(repo_key)
    if _org_id_pre is None:
        return 0
    with db_lock:
        _replay_round = 0
        while True:
            c = db.cursor()
            try:
                c.execute(
                    "SELECT seq, idempotency_key, payload FROM events "
                    "WHERE repo_key=? AND issue_id=? AND agent_type=? "
                    "AND event_type='a2a_event' AND status='queued' ORDER BY seq ASC",
                    (repo_key, issue_id, agent_type))
                for _seq, _ik, _raw in (c.fetchall() or []):
                    _row_key = ""
                    try:
                        _p = json.loads(_raw or "{}")
                        if isinstance(_p, dict):
                            _qm = _p.get("_a2a_queue") or {}
                            if isinstance(_qm, dict):
                                _row_key = str(_qm.get("context_key") or "")
                    except Exception:
                        _row_key = ""
                    if not _row_key:
                        _row_key = a2a_event_context_key(_ik or "", _raw or "")
                    if not context_key or _row_key == context_key:
                        return -int(_seq)
                _seq = _insert_event_row(
                    c, repo_key, "a2a_event", title, issue_id, agent_type, "a2a", "",
                    summary, _payload, "queued", "", "", "", idempotency_key, "",
                    org_id=_org_id_pre, skill=skill)
                if _seq:
                    # Issue #6583：排队事件 accepted 回执带真实 seq 落盘。
                    from src.domains.runtime.pipeline.dispatch_closure import (
                        RECEIPT_ACCEPTED)
                    _apply_dispatch_receipt(
                        _payload, RECEIPT_ACCEPTED, issue=issue_id,
                        target_node=agent_type, event_seq=_seq)
                    c.execute("UPDATE events SET payload=? WHERE seq=?",
                              (json.dumps(_payload, ensure_ascii=False), _seq))
                    db.commit()
                    return _seq
                # Issue #2741：WAL 校验失败（行未写入）返回 0，按 status 分流重试。
                idempotency_key, _replay_round, _retried = _retry_replay_key(
                    repo_key, idempotency_key, _payload, _replay_round)
                if _retried:
                    db.rollback()
                    continue
                db.rollback()
                return 0
            except Exception as e:
                log.warning(f"append_queued_a2a_event failed repo={repo_key} issue={issue_id} "
                            f"agent={agent_type}: {e}")
                # Issue #2741：真实唯一键冲突在 INSERT 处抛 IntegrityError 落到此处。
                # 旧事件为 failed/cancelled/superseded 时派生新键重试，否则返回已存在 seq 负值。
                try:
                    db.rollback()
                except Exception:
                    pass
                idempotency_key, _replay_round, _retried = _retry_replay_key(
                    repo_key, idempotency_key, _payload, _replay_round)
                if _retried:
                    continue
                _existing = _existing_seq_for_idempotency(repo_key, idempotency_key)
                if _existing:
                    return _existing
                return 0


# ====== Issue #5418：A2A 目标引擎不可达时的持久排队 ======
A2A_QUEUE_REASON_ENGINE_UNREACHABLE = "engine_unreachable"
# 数值口径（架构守护 B2 占位法，policy bound 非实测最终值）：
#   A2A_QUEUE_TTL_DEFAULT_SECONDS=86400 <undecided: 需要目标引擎最长不可达窗口
#     （多实例滚动升级/故障恢复时长分布 p99）实测——TTL 过短丢排队事件，过长积压>
#   A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS=30 <undecided: 需要目标引擎恢复时长
#     分布（p95）实测来收敛续投退避>
# 已有 env override（GRAPE_A2A_QUEUE_*），测量到位后收敛最终值
# （见 docs/issue-5418/pending-values.md）。
A2A_QUEUE_TTL_DEFAULT_SECONDS = 86400
A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS = 30


def a2a_queue_ttl_seconds() -> int:
    """Issue #5418：队列事件 TTL（秒，env 可调，默认 24h）。"""
    try:
        return max(60, int(_env_int("GRAPE_A2A_QUEUE_TTL_SECONDS",
                                    A2A_QUEUE_TTL_DEFAULT_SECONDS)))
    except Exception:
        return A2A_QUEUE_TTL_DEFAULT_SECONDS


def a2a_queue_retry_backoff_seconds() -> int:
    """Issue #5418：目标仍不可达时的续投退避（秒，env 可调，默认 30s）。"""
    try:
        return max(1, int(_env_int("GRAPE_A2A_QUEUE_RETRY_BACKOFF_SECONDS",
                                   A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS)))
    except Exception:
        return A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS


def _a2a_queue_iso_after(seconds: float) -> str:
    # 亚秒级延后（如批间隔 500ms）必须保留小数，``int()`` 会把 0.5s 截断成 0s。
    from datetime import datetime, timedelta, timezone as _tz
    return (datetime.now(_tz.utc) + timedelta(seconds=max(0.0, float(seconds or 0)))).isoformat()


def _a2a_queue_parse_iso(value) -> datetime | None:
    from datetime import datetime, timezone as _tz
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz.utc)
    return dt


def a2a_queue_is_expired(qinfo: dict) -> bool:
    """队列事件是否已超过 TTL（无 expires_at 视为未过期，兼容历史行）。"""
    from datetime import datetime, timezone as _tz
    if not isinstance(qinfo, dict):
        return False
    exp = _a2a_queue_parse_iso(qinfo.get("expires_at"))
    return bool(exp and exp <= datetime.now(_tz.utc))


def a2a_queue_retry_due(qinfo: dict) -> bool:
    """续投退避是否已到点；无 next_attempt_at 视为立即可投。"""
    from datetime import datetime, timezone as _tz
    if not isinstance(qinfo, dict):
        return True
    due = _a2a_queue_parse_iso(qinfo.get("next_attempt_at"))
    return due is None or due <= datetime.now(_tz.utc)


def _a2a_queue_history(qinfo: dict, state: str, at: str, reason: str = "") -> list:
    history = qinfo.get("history")
    history = list(history) if isinstance(history, list) else []
    entry = {"state": state, "at": at}
    if reason:
        entry["reason"] = str(reason)[:200]
    history.append(entry)
    return history[-20:]


def requeue_a2a_event_engine_unreachable(
        seq: int, *, reason: str = A2A_QUEUE_REASON_ENGINE_UNREACHABLE,
        dispatch_evt: dict | None = None, dedup_key: str = "",
        ttl_seconds: int | None = None, runtime_id: int = 0,
        backend: str = "", skill_name: str = "", skill_id: int = 0,
        skill_path: str = "", queue_kind: str = A2A_QUEUE_REASON_ENGINE_UNREACHABLE,
        defer_seconds: float = 0) -> dict:
    """把已建事件原地转回持久 queued（引擎不可达 #5418 / 出站限流 #6407）。

    复用同一事件 seq（不新建失败/排队双行），调用方响应与巡检看到的是同一对象：
    - 状态 running/dispatched → queued，清空终态/启动时间；
    - payload._a2a_queue 写入 dedup_key / TTL / 退避时点 / 状态流转历史；
    - dispatch 段保留重投所需 evt/技能/runtime 信息。

    Issue #6407：``queue_kind`` 允许区分「引擎不可达」与「出站限流」两类排队；
    ``defer_seconds`` 给出首次重投的最短延后，配合 drain 侧 ``_not_before`` 校验。

    仅允许非终态事件转换；事件不存在或已终态返回空 dict（由调用方回退失败语义）。
    """
    seq = int(seq or 0)
    if seq <= 0:
        return {}
    ttl = a2a_queue_ttl_seconds() if ttl_seconds is None else max(60, int(ttl_seconds))
    from datetime import datetime, timezone as _tz
    now = datetime.now(_tz.utc)
    now_iso = now.isoformat()
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute(
                "SELECT repo_key, issue_id, agent_type, payload, status, idempotency_key, "
                "skill FROM events WHERE seq=?", (seq,)).fetchone()
            if not row or str(row[4] or "") not in ("running", "dispatched"):
                return {}
            _repo_key, _issue_id, _agent_type, _raw, _status, _ik, _skill = row
            try:
                payload = json.loads(_raw or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            qinfo = payload.get("_a2a_queue")
            if not isinstance(qinfo, dict):
                qinfo = {}
            expires_at = qinfo.get("expires_at") or _a2a_queue_iso_after(ttl)
            if not dedup_key:
                dedup_key = (qinfo.get("dedup_key") or qinfo.get("context_key")
                             or a2a_event_context_key(_ik or "", _raw or ""))
            _dedup_key = dedup_key
            _defer = max(0.0, float(defer_seconds or 0))
            next_attempt_at = _a2a_queue_iso_after(_defer) if _defer else now_iso
            qinfo.update({
                "queue_kind": str(queue_kind or A2A_QUEUE_REASON_ENGINE_UNREACHABLE),
                "state": "queued",
                "reason": reason,
                "dedup_key": _dedup_key,
                "ttl_seconds": ttl,
                "expires_at": expires_at,
                "enqueued_at": qinfo.get("enqueued_at") or now_iso,
                "next_attempt_at": next_attempt_at,
                "attempts": int(qinfo.get("attempts") or 0),
                "history": _a2a_queue_history(qinfo, "queued", now_iso, reason),
            })
            if _defer:
                # drain 的 ``_claim_and_dispatch_queued`` 以 payload._not_before 为准，
                # 两处时点保持一致，避免同一排队行被提前补派。
                payload["_not_before"] = next_attempt_at
            dispatch_info = qinfo.get("dispatch")
            if not isinstance(dispatch_info, dict):
                dispatch_info = {}
            _effective_skill = str(
                skill_name or dispatch_info.get("skill_name") or _skill or "")
            dispatch_info.update({
                "runtime_id": int(runtime_id or dispatch_info.get("runtime_id") or 0),
                "backend": backend or dispatch_info.get("backend") or "",
                "skill_name": _effective_skill,
                "skill_id": skill_id or dispatch_info.get("skill_id") or 0,
                "skill_path": skill_path or dispatch_info.get("skill_path") or "",
            })
            if isinstance(dispatch_evt, dict):
                dispatch_info["evt"] = dispatch_evt
            qinfo["dispatch"] = dispatch_info
            payload["_a2a_queue"] = qinfo
            result = f"[a2a_queued] {reason}"[:500]
            c.execute(
                "UPDATE events SET status='queued', payload=?, result=?, skill=?, "
                "started_at='', completed_at='', exit_code=NULL "
                "WHERE seq=? AND status IN ('running','dispatched')",
                (json.dumps(payload, ensure_ascii=False), result,
                 _effective_skill, seq))
            ok = c.rowcount == 1
            if ok:
                db.commit()
            else:
                db.rollback()
                return {}
            log.info(f"A2A #5418/#6407: event requeued kind={qinfo['queue_kind']} "
                     f"seq={seq} repo={_repo_key} agent={_agent_type} "
                     f"expires_at={expires_at}")
        except Exception as e:
            log.warning(f"A2A #5418: requeue event failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return {}
    # 保留/重占活跃守卫：queued 期间仍应阻止同 issue+agent 并发直派（补派时 allow_seq 放行）。
    try:
        from src.domains.runtime.event_store import claim_event_guard, update_event_guard_seq
        claim_event_guard(_repo_key, _issue_id or "#0", _agent_type)
        update_event_guard_seq(_repo_key, _issue_id or "#0", _agent_type, seq)
    except Exception as e:
        log.debug(f"A2A #5418: re-claim guard failed seq={seq}: {e}")
    return {"queued": True, "queue_seq": seq, "seq": seq,
            "reason": reason, "expires_at": expires_at,
            "dedup_key": _dedup_key, "ttl_seconds": ttl}


def mark_a2a_queue_delivered(seq: int) -> bool:
    """Issue #5418：队列补派成功后记录 queued → delivered 流转（payload 维度）。"""
    seq = int(seq or 0)
    if seq <= 0:
        return False
    from datetime import datetime, timezone as _tz
    now_iso = datetime.now(_tz.utc).isoformat()
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute("SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
            if not row:
                return False
            try:
                payload = json.loads(row[0] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            qinfo = payload.get("_a2a_queue")
            if not isinstance(qinfo, dict):
                qinfo = {}
            qinfo.update({
                "state": "delivered",
                "delivered_at": now_iso,
                "last_error": "",
                "history": _a2a_queue_history(qinfo, "delivered", now_iso),
            })
            payload["_a2a_queue"] = qinfo
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(payload, ensure_ascii=False), seq))
            db.commit()
            log.info(f"A2A #5418: queued event delivered seq={seq}")
            return True
        except Exception as e:
            log.warning(f"A2A #5418: mark delivered failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return False


def mark_a2a_queue_retry(seq: int, *, reason: str = "",
                         backoff_seconds: int | None = None) -> dict:
    """Issue #5418：续投失败仍不可达时回 queued，累加 attempts 并写退避时点。

    返回更新后的 qinfo（含 expired 标记）；事件不存在/已非 running 返回空 dict。
    超过 TTL 时调用方应改走终态失败（本函数不再把事件回 queued）。
    """
    seq = int(seq or 0)
    if seq <= 0:
        return {}
    backoff = (a2a_queue_retry_backoff_seconds() if backoff_seconds is None
               else max(1, int(backoff_seconds)))
    from datetime import datetime, timezone as _tz
    now_iso = datetime.now(_tz.utc).isoformat()
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute("SELECT payload, status FROM events WHERE seq=?", (seq,)).fetchone()
            if not row or str(row[1] or "") != "running":
                return {}
            try:
                payload = json.loads(row[0] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            qinfo = payload.get("_a2a_queue")
            if not isinstance(qinfo, dict):
                qinfo = {}
            if a2a_queue_is_expired(qinfo):
                return {"expired": True, **qinfo}
            qinfo.update({
                "state": "queued",
                "attempts": int(qinfo.get("attempts") or 0) + 1,
                "last_error": str(reason or "")[:200],
                "next_attempt_at": _a2a_queue_iso_after(backoff),
                "history": _a2a_queue_history(qinfo, "queued", now_iso,
                                              f"retry: {str(reason or '')[:160]}"),
            })
            payload["_a2a_queue"] = qinfo
            c.execute(
                "UPDATE events SET status='queued', payload=?, result=?, "
                "started_at='', completed_at='', exit_code=NULL "
                "WHERE seq=? AND status='running'",
                (json.dumps(payload, ensure_ascii=False),
                 f"[a2a_queue_retry] {str(reason or '')[:200]}", seq))
            if c.rowcount != 1:
                db.rollback()
                return {}
            db.commit()
            return qinfo
        except Exception as e:
            log.warning(f"A2A #5418: mark retry failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return {}


def mark_a2a_queue_expired(seq: int, reason: str = "") -> bool:
    """Issue #5418：给 TTL 过期事件写 expired 状态流转留痕（终态由 _fail_event 写）。"""
    seq = int(seq or 0)
    if seq <= 0:
        return False
    from datetime import datetime, timezone as _tz
    now_iso = datetime.now(_tz.utc).isoformat()
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute("SELECT payload FROM events WHERE seq=?", (seq,)).fetchone()
            if not row:
                return False
            try:
                payload = json.loads(row[0] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            qinfo = payload.get("_a2a_queue")
            if not isinstance(qinfo, dict):
                qinfo = {}
            qinfo.update({
                "state": "expired",
                "expired_at": now_iso,
                "last_error": str(reason or "")[:200],
                "history": _a2a_queue_history(qinfo, "expired", now_iso, reason),
            })
            payload["_a2a_queue"] = qinfo
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(payload, ensure_ascii=False), seq))
            db.commit()
            return True
        except Exception as e:
            log.warning(f"A2A #5418: mark expired failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return False


# ====== Issue #5418：A2A 目标引擎不可达时的持久排队 ======
A2A_QUEUE_REASON_ENGINE_UNREACHABLE = "engine_unreachable"
A2A_QUEUE_TTL_DEFAULT_SECONDS = 86400
A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS = 30


def find_event_by_idempotency_key(repo_key: str, idempotency_key: str) -> dict | None:
    """Issue #544 L2：按 (repo_key, idempotency_key) 查已有 A2A 事件（核对/去重共用）。"""
    if not repo_key or not idempotency_key:
        return None
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, issue_id, event_type, agent_type, title, status, created_at,"
                " completed_at, payload FROM events"
                " WHERE repo_key=? AND idempotency_key=? ORDER BY seq DESC LIMIT 1",
                (repo_key, idempotency_key))
            row = c.fetchone()
        if not row:
            return None
        return {"seq": row[0], "issue_id": row[1] or "", "event_type": row[2] or "",
                "agent_type": row[3] or "", "title": row[4] or "", "status": row[5] or "",
                "created_at": row[6] or "", "completed_at": row[7] or "",
                "payload": row[8] or ""}
    except Exception as e:
        log.warning(f"find_event_by_idempotency_key failed: {e}")
        return None


def set_event_idempotency_key(seq: int, idempotency_key: str,
                              repo_key: str = "") -> bool:
    """给已存在事件补写幂等键（Issue #7692 回填单条幂等）。

    补发事件由既有 ``issue_opened`` 路由创建，路由本身不带幂等键；回填在事件落库后
    写入 ``backfill:{issue_number}:issue_opened``，由 ``(repo_key, idempotency_key)``
    唯一索引兜底重复派发。

    只在目标行尚无幂等键时写入：该 seq 已被另一键占用（并发回填）→ 不覆盖、返回
    False；事件行不存在（命中 0 行）→ 返回 False；目标行已是同一键 → 返回 True。
    ``repo_key`` 仅用于日志。
    """
    if not seq or not idempotency_key:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT idempotency_key FROM events WHERE seq=?",
                      (int(seq),))
            row = c.fetchone()
            if not row:
                return False
            current = str(row[0] or "")
            if current == idempotency_key:
                return True
            if current:
                return False
            c.execute("UPDATE events SET idempotency_key=? WHERE seq=? "
                      "AND (idempotency_key IS NULL OR idempotency_key='')",
                      (idempotency_key, int(seq)))
            if not c.rowcount:
                db.commit()
                return False
            db.commit()
            return True
    except Exception as e:
        log.warning(f"set_event_idempotency_key failed seq={seq} repo={repo_key}: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return False


#: 不计入「已被受理」的证据事件状态（失败/跳过/取消/超时/阻塞均不代表交办成功）。
#: 从 kernel 单一终态词表 ``TERMINAL_TASK_STATUSES`` 派生，再补齐 events 域专用别名：
#: - ``timeout``：``events.status`` 的超时终态（见本模块 ``append_event`` 的终态集，
#:   ``timeout_failed`` 仅是 ``agent_tasks`` 词表，不是 events.status 枚举值）；
#: - ``skipped``：事件级跳过（与 ``_GUARD_TERMINAL_EVENT_STATUSES`` 对齐）。
#: 这样 ``events``/``agent_tasks`` 两套词表的终态不再各维护一份、漏掉 ``timeout``。
_A2A_REJECTED_EVENT_STATUSES = tuple(sorted(
    (set(TERMINAL_TASK_STATUSES) - {"completed"}) | {"timeout", "skipped"}))


def find_accepted_a2a_repo_key(repo_keys) -> str:
    """在候选键里找出已有**被受理** a2a 事件的 repo_key（Issue #5193）。

    用途：``a2a status`` 与 ``a2a handoff`` 共用同一托管判定——handoff 已受理
    的仓库（事件以某个候选键落库）即使尚未落 ``managed_repos`` 行，也应视为
    已知目标，不得在查询侧再报 ``A2A_TARGET_NOT_MANAGED``。失败/跳过/取消类
    事件不算证据（交办并未成功），无命中返回空串。
    """
    keys = [str(k) for k in (repo_keys or []) if str(k)]
    if not keys:
        return ""
    ph = ",".join(["?"] * len(keys))
    rejected = ",".join(["?"] * len(_A2A_REJECTED_EVENT_STATUSES))
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT repo_key FROM events WHERE event_type='a2a_event' "
                f"AND repo_key IN ({ph}) "
                f"AND (status IS NULL OR status NOT IN ({rejected})) "
                "ORDER BY seq DESC LIMIT 1",
                tuple(keys) + tuple(_A2A_REJECTED_EVENT_STATUSES))
            row = c.fetchone()
        return str(row[0]) if row and row[0] else ""
    except Exception as e:
        log.warning(f"find_accepted_a2a_repo_key failed: {e}")
        return ""


def find_recent_same_event(repo_key: str, issue_id: str, agent_type: str,
                           event_type: str, window_seconds: int = 60) -> int:
    """同 (repo,issue,agent,event_type) 在近窗内是否已有事件，返回其 seq（无则 0）。

    时间口径：cutoff 由 db_now_str 按存储层口径生成（MySQL=CST 墙钟 / SQLite=UTC），
    与 events.created_at 的写入口径一致。**不可**改用 _utc_now_str()——那是 Python
    UTC 字符串，与 MySQL 下的 created_at 差 8 小时，会把窗口放大成 8 小时（Issue #1487
    衍生：PR 评论 note_hook_pr 被静默判重吞掉）。
    """
    from src.kernel.time_utils import db_now_str
    cutoff = db_now_str(-window_seconds)
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT seq FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
            "AND event_type=? AND created_at >= ? ORDER BY seq DESC LIMIT 1",
            (repo_key, issue_id or "#0", agent_type, event_type, cutoff))
        row = c.fetchone()
        return row[0] if row else 0


def claim_event_guard(repo_key: str, issue_id: str, agent_type: str) -> bool:
    """原子抢占事件活跃守卫（duplicate-issue-opened-event-fix-design.md 方案 A）。

    (repo, issue, agent) 唯一约束：INSERT OR IGNORE 成功（rowcount=1）= 抢占成功；
    失败 = 已有活跃事件（含近窗），跨进程互斥由数据库唯一索引保证。
    """
    try:
        _now = _utc_now_str()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO event_active_guard (repo_key, issue_id, agent_type, seq, created_at) "
                "VALUES (?,?,?,0,?)",
                (repo_key, issue_id, agent_type, _now))
            db.commit()
            return c.rowcount == 1
    except Exception as e:
        log.warning(f"claim_event_guard failed ({repo_key}, {issue_id}, {agent_type}): {e}")
        return False


def update_event_guard_seq(repo_key: str, issue_id: str, agent_type: str, seq: int) -> None:
    """把守卫行的 seq 记录为对应当前事件（抢占成功后回填）。"""
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE event_active_guard SET seq=? WHERE repo_key=? AND issue_id=? AND agent_type=? AND seq=0",
                (seq, repo_key, issue_id, agent_type))
            db.commit()
    except Exception as e:
        log.warning(f"update_event_guard_seq failed seq={seq}: {e}")


def release_event_guard(repo_key: str, issue_id: str, agent_type: str, seq: int) -> None:
    """释放守卫（事件进入终态）。仅当守卫被当前 seq 持有才删除，避免误删新事件守卫。"""
    try:
        with db_lock:
            c = db.cursor()
            release_event_guard_on_cursor(c, repo_key, issue_id, agent_type, seq)
            db.commit()
    except Exception as e:
        log.warning(f"release_event_guard failed seq={seq}: {e}")


# ===== Issue #5119：跨通道阶段在跑互斥（issue_updated / a2a_event 共用）=====
# event_active_guard 的 (repo_key, issue_id, agent_type) 主键即「同 Issue 同阶段」唯一
# 约束。历史实现只有 issue_updated 走这个守卫，a2a_event 无条件豁免，两个通道可以
# 各起一个 runtime。这里把抢占/持有者读取/陈旧回收收敛成共用原语，供 a2a 直派、
# 排队 drain 与巡检复用。
_GUARD_TERMINAL_EVENT_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "timeout_failed", "skipped"})
_GUARD_MISSING_EVENT = "__missing__"
# seq=0 残留守卫的 in-band 回收年龄：与 purge_stale_event_guards 的 30min TTL 同口径。
# purge 的 keyset 从 seq>0 起扫，seq=0（已抢占但事件尚未回填即崩溃）永远不会被它清掉。
_STAGE_GUARD_STALE_SECONDS = 1800


def stage_dispatch_key(repo_key: str, issue_id: str, agent_type: str) -> str:
    """规范化阶段派发键：`issue-stage:<repo>:<issue>:<agent>`（日志/审计用）。

    唯一约束仍由 `event_active_guard` 主键承担；本键只提供跨通道可读标识，
    不区分触发源（issue_updated / a2a_event）。
    """
    return f"issue-stage:{repo_key}:{issue_id or '#0'}:{agent_type or ''}"


def make_stage_guard_holder(repo_key: str, issue_id: str, agent_type: str, *,
                            seq: int = 0, created_at: str = "",
                            event_type: str = "", status: str = "") -> dict:
    """构造阶段守卫持有者视图；调用方填充 seq/created_at/event_type/status。"""
    iid = issue_id or "#0"
    return {"seq": int(seq or 0), "created_at": created_at or "",
            "agent": agent_type, "event_type": event_type or "",
            "status": status or "",
            "stage_key": stage_dispatch_key(repo_key, iid, agent_type)}


def get_event_guard_holder(repo_key: str, issue_id: str, agent_type: str) -> dict:
    """读取当前 (repo, issue, agent) 阶段守卫持有者。

    返回 ``{seq, created_at, agent, event_type, status, stage_key}``；无守卫返回 ``{}``。
    ``seq=0`` 表示已抢占但事件尚未绑定（极短在途窗口）。
    """
    if not (repo_key and agent_type):
        return {}
    iid = issue_id or "#0"
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, created_at FROM event_active_guard "
                "WHERE repo_key=? AND issue_id=? AND agent_type=? LIMIT 1",
                (repo_key, iid, agent_type))
            row = c.fetchone()
            if not row:
                return {}
            hseq = int(row[0] or 0)
            info = make_stage_guard_holder(
                repo_key, iid, agent_type, seq=hseq, created_at=row[1] or "")
            if hseq > 0:
                c.execute(
                    "SELECT event_type, status, created_at FROM events WHERE seq=? LIMIT 1",
                    (hseq,))
                er = c.fetchone()
                if er:
                    info["event_type"] = er[0] or ""
                    info["status"] = er[1] or ""
                    info["created_at"] = er[2] or info["created_at"]
                else:
                    info["status"] = _GUARD_MISSING_EVENT
            return info
    except Exception as e:  # noqa: BLE001 - 读失败按无持有者放行，不阻断派发
        log.warning(f"get_event_guard_holder failed ({repo_key}, {issue_id}, {agent_type}): {e}")
        return {}


def claim_stage_guard_on_cursor(c, repo_key: str, issue_id: str, agent_type: str,
                                allow_seq: int = 0, now: str = "") -> tuple:
    """在调用方持有的游标/事务上原子抢占阶段守卫（共享原语）。

    全局 ``claim_stage_guard``（event_store）与事件派发层的 ``_rt_claim_stage_guard``
    （event_pipeline）都走这里，避免「抢占→回读→陈旧回收→重抢」两份实现与终态
    常量单边漂移。调用方负责 ``commit``/事务边界。

    返回 ``(True, {})`` 表示本路获得执行权；``(False, holder)`` 表示同阶段已有
    在跑持有者。``allow_seq`` 允许同一事件 seq 幂等重入（redispatch / drain 自身）。

    陈旧自愈：持有行绑定的 seq 已终态或事件行缺失（旁路直接 SQL 写终态、任务清理）
    时回收并重试一次，避免残留守卫把同阶段后续派发阻塞到 TTL（30min）。
    """
    iid = issue_id or "#0"
    _now = now or _utc_now_str()
    c.execute(
        "INSERT OR IGNORE INTO event_active_guard "
        "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
        (repo_key, iid, agent_type, _now))
    if c.rowcount == 1:
        return True, {}
    c.execute(
        "SELECT seq, created_at FROM event_active_guard "
        "WHERE repo_key=? AND issue_id=? AND agent_type=? LIMIT 1",
        (repo_key, iid, agent_type))
    row = c.fetchone()
    if not row:
        # 并发释放后消失：重抢一次。
        c.execute(
            "INSERT OR IGNORE INTO event_active_guard "
            "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
            (repo_key, iid, agent_type, _now))
        return (c.rowcount == 1), {}
    hseq = int(row[0] or 0)
    if hseq == 0 and row[1] and str(row[1]) < _utc_now_str(-_STAGE_GUARD_STALE_SECONDS):
        # QA 复审：seq=0 是「已抢占但事件尚未回填」的极短在途窗口，进程崩溃即残留；
        # purge_stale_event_guards 只扫 seq>0，无法自愈。这里对超龄 seq=0 做 in-band
        # 回收并重抢一次，避免只能等 TTL 之外的永久阻塞。
        c.execute(
            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? AND seq=0",
            (repo_key, iid, agent_type))
        c.execute(
            "INSERT OR IGNORE INTO event_active_guard "
            "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
            (repo_key, iid, agent_type, _now))
        if c.rowcount == 1:
            return True, {}
        c.execute(
            "SELECT seq, created_at FROM event_active_guard "
            "WHERE repo_key=? AND issue_id=? AND agent_type=? LIMIT 1",
            (repo_key, iid, agent_type))
        row = c.fetchone()
        if not row:
            return True, {}
        hseq = int(row[0] or 0)
    if allow_seq and hseq == int(allow_seq):
        return True, make_stage_guard_holder(
            repo_key, iid, agent_type, seq=hseq, created_at=row[1] or "")
    event_type, status, created_at = "", "", row[1] or ""
    if hseq > 0:
        c.execute(
            "SELECT event_type, status, created_at FROM events WHERE seq=? LIMIT 1",
            (hseq,))
        er = c.fetchone()
        if er:
            event_type, status = er[0] or "", er[1] or ""
            created_at = er[2] or created_at
        else:
            status = _GUARD_MISSING_EVENT
    if hseq > 0 and (status == _GUARD_MISSING_EVENT
                     or str(status).strip().lower() in _GUARD_TERMINAL_EVENT_STATUSES):
        c.execute(
            "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
            "AND agent_type=? AND seq=?",
            (repo_key, iid, agent_type, hseq))
        c.execute(
            "INSERT OR IGNORE INTO event_active_guard "
            "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
            (repo_key, iid, agent_type, _now))
        if c.rowcount == 1:
            return True, {}
    holder = make_stage_guard_holder(
        repo_key, iid, agent_type, seq=hseq, created_at=created_at,
        event_type=event_type,
        status="" if status == _GUARD_MISSING_EVENT else status)
    return False, holder


def claim_stage_guard(repo_key: str, issue_id: str, agent_type: str,
                      allow_seq: int = 0) -> tuple:
    """原子抢占阶段守卫；跨通道（issue_updated / a2a_event）共用。

    返回 ``(True, {})`` 表示本路获得执行权；``(False, holder)`` 表示同阶段已有
    在跑持有者。``allow_seq`` 允许同一事件 seq 幂等重入（redispatch / drain 自身）。
    抢占/回读/陈旧回收复用 ``claim_stage_guard_on_cursor`` 单一原语。

    fail-open 取舍（与同表 ``claim_event_guard`` 的 fail-closed 不同）：本守卫是跨
    通道「防重复」的增强门禁，异常时若 fail-closed 会让全量 issue_updated/a2a 派发
    停摆（可用性损失大于重复派发）；重复可由 ``detect_concurrent_running_overlaps``
    巡检写 ``event_skipped`` + WARNING 事后审计，故此处异常放行。``claim_event_guard``
    是单通道语义正确性门禁，故障时宁可拒绝也不重复执行。
    """
    if not (repo_key and agent_type):
        return True, {}
    try:
        with db_lock:
            c = db.cursor()
            ok, holder = claim_stage_guard_on_cursor(
                c, repo_key, issue_id, agent_type, allow_seq=allow_seq,
                now=_utc_now_str())
            db.commit()
            return ok, holder
    except Exception as e:  # noqa: BLE001 - 守卫故障 fail-open，避免全量派发被阻断
        log.warning(f"claim_stage_guard failed ({repo_key}, {issue_id}, {agent_type}): {e}")
        return True, {}


# B2 数值五源（MR !2672 平台复审）：审计去重窗 600s = 业务要求
# docs/issue-5119/plan.md「10 分钟去重窗避免每 tick 重复刷审计」；回看窗 604800s(7天)
# 为 policy bound 上界。二者均 env 可覆盖以便测量后调参；
# OVERLAP_AUDIT_WINDOW_SECONDS=<undecided: 需要「真实并发重叠」与「巡检刷屏率」的观测统计>
# OVERLAP_LOOKBACK_SECONDS=<undecided: 需要 running/dispatched 事件最长存活时长实测>
import os as _overlap_env_mod
_OVERLAP_AUDIT_WINDOW_SECONDS = int(
    (_overlap_env_mod.environ.get("GRAPE_OVERLAP_AUDIT_WINDOW_SECONDS") or "600").strip() or 600)
_OVERLAP_LOOKBACK_SECONDS = int(
    (_overlap_env_mod.environ.get("GRAPE_OVERLAP_LOOKBACK_SECONDS") or "604800").strip() or 604800)


def detect_concurrent_running_overlaps(
        audit_window_seconds: int = _OVERLAP_AUDIT_WINDOW_SECONDS,
        lookback_seconds: int = _OVERLAP_LOOKBACK_SECONDS) -> list:
    """巡检同 (repo, issue, agent) 并发 running/dispatched 窗口并写审计。

    Issue #5119 验收「并发 running 窗口有告警/审计记录」：每次扫描把首次发现的
    重叠组写 ``event_skipped(event_type='dispatch_overlap')`` 并输出 WARNING；
    同一组在窗口内已留痕则不重复刷审计。返回本次新留痕的重叠组列表。

    时间口径（QA S1）：审计去重窗 cutoff 与 ``event_skipped.created_at``（DB 默认
    ``NOW()``/``datetime('now')`` 墙钟）比较，必须用 ``db_now_str``；用
    ``_utc_now_str`` 会在 MySQL CST 下把 10min 窗放大成 8h+。
    扫描范围（QA S2）：``status IN ('running','dispatched')`` 走 ``idx_events_status``，
    并加 ``created_at >= lookback`` 上界，避免每 60s 全表 GROUP BY 长持域锁。
    """
    from src.kernel.time_utils import db_now_str
    found = []
    window = max(int(audit_window_seconds or 0), 1)
    cutoff = db_now_str(-window)
    lookback = db_now_str(-max(int(lookback_seconds or 0), window))
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT repo_key, issue_id, agent_type, COUNT(*) AS n, "
                "MIN(seq) AS first_seq, MAX(seq) AS last_seq FROM events "
                "WHERE status IN ('running','dispatched') AND created_at >= ? "
                "GROUP BY repo_key, issue_id, agent_type HAVING COUNT(*) > 1",
                (lookback,))
            # 外层逐行 fetchone（不在 db_lock 内整批 fetchall，避免 A7 bulk-scan 门禁），
            # 组内计数用**独立游标** _pc：复用同一 cursor 跑 event_skipped COUNT 会
            # 覆盖外层 GROUP BY 结果集，导致多重叠组只审计首个（QA 复审必修）。
            _pc = db.cursor()
            while True:
                row = c.fetchone()
                if not row:
                    break
                repo_key, issue_id, agent_type, n, first_seq, last_seq = row
                marker = f"%agent={agent_type}%"
                _pc.execute(
                    "SELECT COUNT(*) FROM event_skipped WHERE repo_key=? AND issue_id=? "
                    "AND event_type='dispatch_overlap' "
                    "AND reason='concurrent_running_overlap' AND detail LIKE ? "
                    "AND created_at >= ?",
                    (repo_key, issue_id or "", marker, cutoff))
                _seen = _pc.fetchone()
                if _seen and int(_seen[0] or 0) > 0:
                    continue
                found.append({"repo_key": repo_key, "issue_id": issue_id or "",
                              "agent_type": agent_type, "count": int(n or 0),
                              "first_seq": int(first_seq or 0),
                              "last_seq": int(last_seq or 0)})
    except Exception as e:  # noqa: BLE001 - 巡检失败不影响调度
        log.warning(f"detect_concurrent_running_overlaps query failed: {e}")
        return found
    for item in found:
        detail = (f"agent={item['agent_type']} count={item['count']} "
                  f"seqs={item['first_seq']}..{item['last_seq']}")
        log.warning(
            "A2A_CONCURRENT_RUNNING_ALERT: repo=%s issue=%s agent=%s count=%s "
            "seqs=%s..%s (same issue+stage has overlapping running events)",
            item["repo_key"], item["issue_id"], item["agent_type"],
            item["count"], item["first_seq"], item["last_seq"])
        try:
            append_skipped_event(item["repo_key"], "dispatch_overlap",
                                 "concurrent_running_overlap", detail,
                                 issue_id=item["issue_id"])
        except Exception as _ae:  # noqa: BLE001
            log.warning(f"detect_concurrent_running_overlaps audit failed: {_ae}")
    return found


# ===== Issue #3794: TTL 清理分批契约 =====
# 旧实现单大事务 DELETE + 相关子查询（agent_tasks 缺 (event_seq,status) 组合索引），
# 与 claim/heartbeat/状态回写互相等锁 → InnoDB 1205 锁等待超时，主控 100% 失败。
# 取数依据（审查 C-1「魔法数五源」；实测脚本见 MR 评论，宿主机 MySQL 8.0 上
# 用 12.1 万行 agent_tasks + 2000 行候选守卫跑出）：
#   单批 DELETE(含 NOT EXISTS 复核、索引在位)：50 行 141ms / 100 行 138ms /
#   200 行 138ms / 500 行 138ms —— 批大小在 50~500 之间对单批持锁时长不敏感
#   （差 3ms，开销主要是语句与索引查找的固定成本），所以 200 取的是「够用且不浪费
#   IN 列表」的中值，不是性能拐点。
#   _PURGE_BATCH=200  ← 仓内既有先例：runtime/pipeline/title_backfill.py:88 的
#                       _TITLE_MARKER_QUERY_CHUNK=200（同域、同「热表分批」形态）。
#                       线上实测 event_active_guard 常态仅 7 行（2026-11-24，runtime 库），
#                       一批即可清空；200 是上限而非期望值。
#   _PURGE_MAX_ROUNDS=50 → 10000 行/次 ← 实测常态 7 行，上限留 3 个数量级余量；
#                       有界是为了「清理永不空转」（后台 30s 循环里的同步调用，不能无界）。
#   _LOCK_RETRY_BACKOFF=0.2 ← 仓内既有先例：runtime/im/notify.py:46 的
#                       _RETRY_BACKOFF=0.4（单次亚秒级重试）。取一半，因为这里只重试一次；
#                       +U(0,0.1) 抖动是为了四台主控不同步撞同一行锁。
_PURGE_BATCH = 200            # 单批最大行数（两段短事务，避免长持锁）
_PURGE_MAX_ROUNDS = 50        # 单次调用最多轮数（10000 行/次上限，防无界循环/空转）
_LOCK_RETRY_BACKOFF_SECONDS = 0.2  # 1205 短退避基线（加随机抖动，避免多主控同步重试）
# 可重试的 InnoDB 锁冲突：1205 锁等待超时 / 1213 死锁（后者由引擎自动回滚事务，
# 语义同样是「稍后重试即可」）。失败一次就放弃会让 TTL 自愈继续卡住（Issue #3794）。
_RETRYABLE_LOCK_ERROR_CODES = (1205, 1213)
# 单批 DELETE 的行锁等待上限（秒）：MySQL 默认 50s，在进程级 db_lock 内等满会冻全站
# 语句级行锁上限：3s。实测依据（Issue #3794 事故，2026-11-24）——
#   旧实现持全局 db_lock 等 InnoDB 行锁，四台主控 6h 内各冻 15~35 次、单次 49~92s；
#   同期客户端 499 在 30.0s 就 abort（浏览器 "signal is aborted without reason"）。
# 30s 是用户可感知的硬预算，取 10%（3s）为单批持锁上限：撞锁时最多放弃一批、下一轮
# 5min 后自愈，不再把 /api/ping 与静态资源一起拖到 30s。
# 实测（同上脚本）：另一会话持 guard 行锁 6s 时，默认 50s → DELETE 等 6149ms 才成功；
# 上限 3s → 3001ms 抛 1205 并放弃本批 —— 这就是「6s 停顿」变「3s 放弃」的量化差别。仓内既有同类取值：
# runtime/public/__init__.py:1341 的引擎 upsert 对同一张 agent_tasks 热表用 5。
_PURGE_LOCK_WAIT_SECONDS = 3

# rowcount 指标（挂 observability 独立 registry；prometheus 不可用时静默跳过）
_PURGE_METRIC = None


def _is_retryable_lock_error(e: BaseException) -> bool:
    """判定可重试的 InnoDB 锁冲突（pymysql: e.args[0] 为错误码；兜底匹配 message）。"""
    args = getattr(e, "args", None)
    if args and isinstance(args[0], int) and args[0] in _RETRYABLE_LOCK_ERROR_CODES:
        return True
    text = str(e).lower()
    return "lock wait timeout" in text or "deadlock" in text


def _purge_metric_inc(result: str, amount: int = 1) -> None:
    """grape_event_guard_purged_total{result=ok|failed}：ok 按删除行数计，failed 计 1。"""
    global _PURGE_METRIC
    try:
        if _PURGE_METRIC is None:
            from prometheus_client import Counter
            from src.domains.insight.observability import registry
            _PURGE_METRIC = Counter(
                "grape_event_guard_purged_total",
                "event_active_guard TTL purge rows (Issue #3794)",
                ["result"], registry=registry)
        _PURGE_METRIC.labels(result=result).inc(amount)
    except Exception as e:  # noqa: BLE001 - prometheus 不可用不影响清理本身
        log.debug(f"event guard purge metric skipped: {e}")


@_contextmanager
def bounded_lock_wait(c, seconds: int = _PURGE_LOCK_WAIT_SECONDS,
                      rollback_on_restore_failure: bool = False):
    """把本连接的 InnoDB 行锁等待上限临时压到 `seconds`，退出时还原。

    共享版（Issue #6864）：db_lock 内的写语句等 InnoDB 行锁无上界（默认 50s），
    持锁 151s 会把 /api/ping/claim 一起饿死。收口写路径（service 的
    set_task_signal / _set_task_late_result / overwrite_task_result）与本清理
    共用同一把尺。

    为什么必须做：`db_lock` 是进程级大锁，DELETE 在锁内等行锁时整个进程（含
    /api/ping 与静态文件）都会排队；MySQL 默认 innodb_lock_wait_timeout=50，
    线上实测单次冻结 49~92s（Issue #3794 事故日志）。取值依据见
    `_PURGE_LOCK_WAIT_SECONDS` 注释。

    降级约定（审查 O3）：SET 被拒（权限/方言/连接异常）时**不抛、不吞掉整批清理**，
    退化成「无上限但仍分批」的旧行为 —— 否则偶发 1205 会变成「每次清理都 0 删除」，
    自愈路径反而彻底失效。还原失败（审查 O2）升为 WARNING，保留一次重试。

    还原失败**默认不回滚**（QA R1）：收口写路径的 UPDATE 与调用方随后的 commit 在
    同一事务里，这里一 rollback 就把尚未提交的写入丢掉，调用方再 commit 只是空提交
    —— 返回成功但结果没落库。清理批次 `_delete_guard_batch` 自己拥有短事务、下一轮
    会重删，才适合回滚清掉残留事务后重试还原，故由它显式传 `rollback_on_restore_failure=True`。
    """
    from src.kernel.session_manager import _is_mysql_backend

    if not _is_mysql_backend():
        yield
        return
    prev = None
    try:
        prev = c.execute("SELECT @@SESSION.innodb_lock_wait_timeout").fetchone()
        prev = int(prev[0]) if prev and prev[0] is not None else None
    except Exception as e:  # noqa: BLE001 - 读不到旧值按 MySQL 默认 50 还原
        log.debug(f"read innodb_lock_wait_timeout failed: {e}")
    try:
        c.execute("SET SESSION innodb_lock_wait_timeout=%d" % int(seconds))
    except Exception as e:  # noqa: BLE001 - 设不上就退化为无上限，不能因此整批失败
        log.warning(f"bound innodb_lock_wait_timeout skipped (degrade to unbounded): {e}")
        yield
        return
    try:
        yield
    finally:
        restore_to = int(prev if prev else 50)
        for attempt in (1, 2):
            try:
                c.execute("SET SESSION innodb_lock_wait_timeout=%d" % restore_to)
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 1:
                    if rollback_on_restore_failure:
                        try:
                            db.rollback()  # 先把可能残留的事务清掉，再试一次还原
                        except Exception as rb:  # noqa: BLE001 - 清理语句本身的错误更重要
                            log.debug(f"rollback before restore retry failed: {rb}")
                    continue
                log.warning(
                    f"restore innodb_lock_wait_timeout={restore_to} failed, this connection "
                    f"keeps the bounded wait until reconnect: {e}")


def _delete_guard_batch(cutoff: str, seqs: list) -> int:
    """短事务删除一批守卫行；DELETE 内重新 NOT EXISTS 复核（防 TOCTOU，§33 不回归）。

    select 与 delete 之间 task 可能转 running——只有 DELETE 内复核才不误删长任务守卫。
    独立 db_lock + commit，批间释放锁给 claim/heartbeat，避免 1205。
    """
    placeholders = ",".join("?" * len(seqs))
    with db_lock:
        c = db.cursor()
        try:
            deleted = 0
            with bounded_lock_wait(c, _PURGE_LOCK_WAIT_SECONDS,
                                   rollback_on_restore_failure=True):
                c.execute(
                    "DELETE FROM event_active_guard WHERE created_at < ? "
                    "AND seq IN (" + placeholders + ") "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM agent_tasks t "
                    "  WHERE t.status IN ('dispatched','running') "
                    "  AND t.event_seq = event_active_guard.seq"
                    ")",
                    (cutoff, *seqs))
                # rowcount 必须在退出 bounded_lock_wait 之前取：退出时 finally 会再执行一条
                # `SET SESSION innodb_lock_wait_timeout=…` 还原语句，MySQLCompatCursor 的
                # rowcount 会跟着那条 SET 变成 0。真库实测（MySQL 8.0.43）：DELETE 删 3 行
                # 立刻读 rowcount=3，再跑一条 SET 后读为 0 —— 在 with 外读会让批次返回值恒为 0，
                # ok 指标与 purged 日志永不出现（QA 原子回归 D1）。sqlite 分支无 SET，测不出来。
                deleted = int(c.rowcount or 0)
            db.commit()
            return deleted
        except Exception:
            # 失败语句所在事务及其已持行锁必须立刻释放：退避后在同一事务里重试会再撞锁，
            # 并且延长对 claim/heartbeat 的持锁时间（与本次优化目标相反）。
            db.rollback()
            raise


def purge_stale_event_guards(max_age_seconds: int = 1800) -> int:
    """TTL 兜底清理守卫行（进程崩溃来不及终态释放时的自愈；默认 30min）。

    守卫作用域仅为"活跃/近窗"，超时删除后允许同 (issue,agent) 重新建事件。
    Issue #372 §12.7: 从 6h 缩短到 30min——活跃 guard 不应存活这么久，
    异常退出后 30min 内自动恢复，不影响用户重试。
    Issue #372 §33: 跳过有运行中 task 的 guard——长任务不应被 TTL 误清理导致重复派发。
    Issue #3794: 重写为两段短事务按 seq 分批（BATCH=200 × 最多 50 轮）：
    先只读 SELECT 候选 seq（不含相关子查询），再逐批短事务 DELETE（内含复核），
    1205/1213 短退避重试一次；失败 WARNING 带 seq 集合、返回累计已删数，不中断后台循环。
    QA #1981 R2：候选窗口按 seq keyset 严格后移 —— 旧实现候选批全被 running/dispatched
    保护时 `deleted == 0 → break` 会整轮结束，剩余可删过期守卫永远清不掉（头阻塞，
    与「守卫自愈失效」同一症状）。现在无论本批删掉多少，窗口都推进到 max(seq) 之后，
    空转只受 _PURGE_MAX_ROUNDS 上限约束。
    """
    total = 0
    cutoff = _utc_now_str(-max_age_seconds)
    last_seq = -1  # keyset 游标：event_active_guard.seq 为 INTEGER NOT NULL DEFAULT 0
    for round_no in range(1, _PURGE_MAX_ROUNDS + 1):
        # 第一段：短只读事务选候选（无相关子查询，不与 agent_tasks 热表互锁）
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT seq FROM event_active_guard WHERE created_at < ? AND seq > ? "
                    f"ORDER BY seq LIMIT {_PURGE_BATCH}",
                    (cutoff, last_seq))
                rows = c.fetchall()
                # 读完立刻结束只读事务（审查 O4）：单库 MySQL 的默认 REPEATABLE READ 会把
                # 快照留到下一次提交，让后面的 DELETE 复查 NOT EXISTS 看到旧版本（§33 保护变弱）。
                # 这里不持有任何写锁，提交空事务只是把快照丢掉；三库拓扑本来就是每语句 autocommit。
                try:
                    db.commit()
                except Exception as e:  # noqa: BLE001 - 快照清理失败不影响本轮清理
                    log.debug(f"purge candidate snapshot commit failed: {e}")
        except Exception as e:
            log.warning(f"purge_stale_event_guards select failed (round {round_no}): {e}")
            _purge_metric_inc("failed")
            return total
        if not rows:
            break
        seqs = [r[0] for r in rows]
        last_seq = max(seqs)  # 窗口严格后移：受保护批也不会再被下一轮选中
        # 第二段：短删除事务；1205/1213 短退避重试一次
        deleted = None
        for attempt in (1, 2):
            try:
                deleted = _delete_guard_batch(cutoff, seqs)
                break
            except Exception as e:
                if attempt == 1 and _is_retryable_lock_error(e):
                    time.sleep(_LOCK_RETRY_BACKOFF_SECONDS + random.uniform(0, 0.1))
                    continue
                log.warning(
                    f"purge_stale_event_guards failed (round {round_no}, "
                    f"seqs_n={len(seqs)} seqs_range={min(seqs) if seqs else -1}..{max(seqs) if seqs else -1}): {e}")
                _purge_metric_inc("failed")
                return total
        total += deleted or 0
        if deleted:
            # 逐批计入 ok：后续轮次失败提前返回时，前面已删行数也不会从指标里丢失。
            _purge_metric_inc("ok", deleted)
        if len(seqs) < _PURGE_BATCH:
            break  # 不足一批 = 已到尾部
    if total:
        log.info(f"purge_stale_event_guards purged={total}")
    return total


def _utc_now_str(offset_seconds: int = 0) -> str:
    """UTC 'YYYY-MM-DD HH:MM:SS'（与 datetime('now') 同形；避免引入 DB 方言差异）。"""
    from datetime import datetime, timezone, timedelta
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%d %H:%M:%S")


def append_terminal_suppressed_event(repo_key: str, *, event_type: str, title: str,
                                     issue_id: str, source: str, actor: str, summary: str,
                                     payload: dict, scene_id: str = "",
                                     entity_type: str = "", comment_id: str = "",
                                     reason: str = "terminal_delivery_suppressed") -> int:
    """Issue #4170：交付终态后 ``issue_comment`` 的「仅记录、不派发」落库。

    终态（承载 PR merged + Issue 仓库态 closed）后的新评论不再派发下游 Agent，
    但仍写一行 ``events``（status='skipped'，payload 带 ``_terminal_suppressed``）
    保留审计轨迹，事件列表/详情可查；同时补 event_skipped 审计。
    保留评论 id 幂等键，重复投递不落重复行。

    Issue #5304：``reason`` 可覆盖（cancelled/failed 终态单的用户追补消息用
    ``issue_terminal_pending``），resume 时据此按 seq 去重补投。

    返回 seq：>0 新写入；<0 幂等命中已存在（abs 为已存在 seq）；0 写入失败。
    """
    _payload = dict(payload or {})
    _reason = reason or "terminal_delivery_suppressed"
    _payload["_terminal_suppressed"] = {
        "suppressed": True,
        "reason": _reason,
        "comment_id": str(comment_id or ""),
        "issue_id": str(issue_id or ""),
    }
    _summary = summary or f"@{actor or 'someone'} 评论了 Issue {issue_id or '?'}（交付终态，仅记录不派发）"
    _seq = append_event(
        repo_key, event_type, title=title, issue_id=issue_id, agent_type="",
        source=source, actor=actor, summary=_summary, payload=_payload,
        status="skipped", result=_reason,
        scene_id=scene_id, entity_type=entity_type,
        idempotency_key=(f"comment:{comment_id}" if comment_id else ""))
    if _seq > 0:
        append_skipped_event(
            repo_key, event_type, _reason,
            detail=(f"comment_id={comment_id or '?'} issue={issue_id or '?'}"),
            issue_id=issue_id or "")
    elif _seq == 0:
        # events 行写入失败：至少落 event_skipped 审计，避免静默丢失终态评论迹
        log.warning(f"append_terminal_suppressed_event: events row failed, "
                    f"fallback to event_skipped (repo={repo_key}, issue={issue_id}, "
                    f"comment={comment_id or '?'})")
        append_skipped_event(
            repo_key, event_type, _reason,
            detail=(f"events_insert_failed comment_id={comment_id or '?'} "
                    f"issue={issue_id or '?'}"),
            issue_id=issue_id or "")
    return _seq


def append_skipped_event(repo_key: str, event_type: str, reason: str, detail: str = "",
                         issue_id: str = ""):
    """写入被跳过/无产出的事件审计记录到 event_skipped 表

    issue_id（Issue #89）：关联 Issue 编号，便于流水线页面展示「部分任务尚未生成流水线事件」。
    """
    with db_lock:
        try:
            c = db.cursor()
            c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) VALUES (?,?,?,?,?)",
                      (repo_key, issue_id or "", event_type, reason, detail))
            db.commit()
            log.info(f"Event skipped: repo={repo_key}, issue={issue_id or ''}, type={event_type}, reason={reason}, detail={detail[:80]}")
        except Exception as e:
            log.warning(f"Event skipped FAILED: {e}")


def merge_event_payload(seq: int, extra: dict) -> bool:
    """Issue #3790：合并事件 payload 字段（读-改-写短事务），供派发门禁回填结构化来源。

    派发门禁（_scene_pool_gate → get_scene_pool_engine_ids）在事件 INSERT 之后才解析出
    `pool_engine_source`，需要把 scene_missing 等来源回填到事件 payload，事件中心才能
    按该字段筛选/区分「场景未注册」与「引擎离线」。旧行 payload 非法 JSON 时以新值重建。

    返回 True=已写入或已是目标值；False=事件不存在/写入失败（不抛，派发不因此失败）。
    """
    if not seq or not isinstance(extra, dict) or not extra:
        return False
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute("SELECT payload FROM events WHERE seq=?", (int(seq),)).fetchone()
            if not row:
                return False
            current = {}
            if row[0]:
                try:
                    current = json.loads(row[0])
                except Exception:
                    current = {}
            if not isinstance(current, dict):
                current = {}
            if all(current.get(k) == v for k, v in extra.items()):
                return True
            current.update(extra)
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(current, ensure_ascii=False), int(seq)))
            db.commit()
            return True
        except Exception as e:
            log.warning(f"merge_event_payload failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return False


def merge_event_failure_info(seq: int, extra: dict) -> bool:
    """把 ``extra`` 并入事件 failure_info（读-改-写短事务，Issue #7091）。

    工作区回收侧在归档/重置落实后才拿到交付物可恢复位置（归档路径/快照标识或
    worktree 未被清空），必须回填到该任务已落库的 failure_info；读侧 ``parse_failure_info``
    才会保留 ``worktree_archive``。非法旧值以新值重建，缺失 ``failure_info`` 列返回 False，
    不抛（回收结论不因取证失败改变）。
    """
    if not seq or not isinstance(extra, dict) or not extra:
        return False
    with db_lock:
        c = db.cursor()
        try:
            if not _events_column_exists(c, "failure_info"):
                return False
            row = c.execute("SELECT failure_info FROM events WHERE seq=?",
                            (int(seq),)).fetchone()
            if not row:
                return False
            current = parse_failure_info(row[0])
            if all(current.get(k) == v for k, v in extra.items()):
                return True
            current.update(extra)
            c.execute("UPDATE events SET failure_info=? WHERE seq=?",
                      (failure_info_json(current), int(seq)))
            db.commit()
            return True
        except Exception as e:
            log.warning(f"merge_event_failure_info failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return False


def build_workspace_identity_payload(identity: dict) -> dict:
    """Issue #2136：构造工作区身份事件字段（唯一形状来源）。

    同时落嵌套 ``workspace_identity`` 与顶层 ``head_sha`` / ``submodule_status``，
    供只读顶层字段的消费侧与实验筛选一致读取；空身份返回 {}（不造空审计字段）。
    """
    if not isinstance(identity, dict) or not identity:
        return {}
    payload = {"workspace_identity": dict(identity)}
    for key in ("head_sha", "submodule_status"):
        val = identity.get(key)
        if val is not None:
            payload[key] = str(val)
    return payload


def merge_workspace_identity(event_seq, identity: dict) -> bool:
    """Issue #2136：把工作区身份并入任务开始事件 payload。

    worker/direct 双路径共用本函数，避免 payload 形状在调用点各自拼装漂移。
    无 event_seq / 空身份 → False（调用方据返回值告警，不静默丢弃）。
    """
    payload = build_workspace_identity_payload(identity)
    if not event_seq or not payload:
        return False
    return bool(merge_event_payload(int(event_seq), payload))


# ====== Issue #3444：评论→Issue 事件内容去重 ======
# 背景：同一评论重复落库时评论 id 不同（两个评论 id，已脱敏），既有
# `comment:<id>` 幂等键无法判重，两个 issue 处理事件并行派发。
# 现按「repo + issue + event_type + 评论内容哈希 + 邻近时间窗」判重：
# 首个事件照常派发，后到事件落 status='skipped' 留痕（summary 带源评论
# id / 原事件 seq），并写 event_skipped(duplicate_comment_content)。
COMMENT_DEDUP_DEFAULT_WINDOW_SECONDS = 1.0
# 注：与 failure_phrasing._env_int / review_materials._clip_env_int 为同口径三副本
# （本处多一层显式告警）；仓库约定为每文件本地小 helper，跨文件抽公共件收益小，
# 故不复用、保持本地。
def _env_int(name: str, default: int) -> int:
    """可选整数环境变量：缺省/非法返回默认值并显式告警（不静默吞）。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning(f"invalid {name} {raw!r}, fallback to {default}")
        return default


# 判重扫描上限：量级估算（近 1 秒窗口内的评论事件远小于该值），无 spec 数值来源，
# 按 L2 登记为待测量项，可用 GRAPE_COMMENT_DEDUP_SCAN_LIMIT 覆盖。
COMMENT_DEDUP_SCAN_LIMIT = _env_int("GRAPE_COMMENT_DEDUP_SCAN_LIMIT", 200)
DUPLICATE_COMMENT_CONTENT_REASON = "duplicate_comment_content"
# Issue #2508 review: named bounds for the content fingerprint, each with a
# reason, instead of bare numbers inside the hash expression.
# digest length: 16 hex chars = 64 bits, same width as the request fingerprint;
# collisions are negligible for the (repo, issue, node) scope.
# 定义上移（Issue #3444 review）：comment_content_fingerprint 在本文件更早处使用，
# 避免跨 130 行的前置引用。
CONTENT_KEY_DIGEST_CHARS = 16


def comment_dedup_window_seconds() -> float:
    """判重时间窗（秒）。默认 1 秒（同秒重复）；<=0 关闭内容去重。

    `GRAPE_COMMENT_DEDUP_WINDOW_SECONDS` 可参数化窗口，非法值回落默认。
    """
    import os as _os
    raw = _os.environ.get("GRAPE_COMMENT_DEDUP_WINDOW_SECONDS", "")
    if raw not in (None, ""):
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError) as e:
            log.debug(f"comment dedup window parse failed ({raw!r}): {e}")
    return COMMENT_DEDUP_DEFAULT_WINDOW_SECONDS


def comment_dedup_now() -> float:
    """判重时钟（epoch 秒）。独立函数便于测试替换时间源。"""
    import time as _time
    return _time.time()


def comment_content_fingerprint(note: str) -> str:
    """评论内容指纹：空白归一后 SHA1 摘要（16 hex），内容相同即同指纹。

    空/纯空白评论归一为空串后同样产生稳定指纹，使 `_dedup` 无条件写入 payload，
    后续同内容空评论也能按内容判重（Spec「新建事件 payload 写入 `_dedup`」）。
    """
    import hashlib as _hashlib
    text = str(note or "").strip()
    return _hashlib.sha1(text.encode("utf-8")).hexdigest()[:CONTENT_KEY_DIGEST_CHARS]


def _comment_dedup_meta(payload) -> dict:
    """从事件 payload 读取 `_dedup` 指纹字典（缺失/非法返回空 dict）。"""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except Exception:
            return {}
    if not isinstance(payload, dict):
        return {}
    meta = payload.get("_dedup")
    return meta if isinstance(meta, dict) else {}


def find_recent_duplicate_comment(repo_key: str, issue_id: str, event_type: str,
                                  content_hash: str, window_seconds: float | None = None,
                                  comment_id: str = "") -> dict:
    """查找同 Issue 同内容且落在时间窗内的评论事件，返回命中依据（无则空 dict）。

    返回 `{seq, comment_id, ts}`：`seq` 为原事件 seq，`comment_id` 为源评论 id。
    仅比较非 `skipped`/`deduped` 的真实处理事件，避免把留痕行当作原事件。

    `comment_id` 非空时按「评论 id 优先」返回：若窗口内已有同评论 id 的事件
    （无论内容），返回带 `same_id=True` 的命中，供调用方走既有
    `duplicate_comment_delivery` 语义；否则才按内容哈希返回原事件，避免同 id
    重投但内容恰与另一评论 id 的原事件相同时被误判为内容去重。
    """
    if not repo_key or not issue_id or not content_hash:
        return {}
    window = comment_dedup_window_seconds() if window_seconds is None else float(window_seconds)
    if window <= 0:
        return {}
    now = comment_dedup_now()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload FROM events WHERE repo_key=? AND issue_id=? "
                "AND event_type=? AND status NOT IN ('skipped','deduped') "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, issue_id, event_type, COMMENT_DEDUP_SCAN_LIMIT))
            rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_recent_duplicate_comment failed: {e}")
        return {}
    first_hit = None
    for seq, raw in rows:
        meta = _comment_dedup_meta(raw)
        hit_id = str(meta.get("comment_id") or "")
        if comment_id and hit_id == str(comment_id):
            # 同评论 id 已存在（无论内容）：优先返回，交由 id 幂等语义处理。
            return {"seq": int(seq), "comment_id": hit_id, "ts": 0.0, "same_id": True}
        if str(meta.get("content_hash") or "") != content_hash:
            continue
        try:
            ts = float(meta.get("ts"))
        except (TypeError, ValueError) as e:
            log.debug(f"comment dedup timestamp parse failed: {e}")
            continue
        if abs(now - ts) > window:
            continue
        if first_hit is None:
            first_hit = {"seq": int(seq), "comment_id": hit_id, "ts": ts}
    return first_hit or {}


def append_comment_dedup_event(repo_key: str, *, event_type: str, title: str, issue_id: str,
                               source: str, agent_type: str, actor: str, dedup: dict,
                               scene_id: str = "", entity_type: str = "") -> int:
    """写入被内容判重短路的后到评论事件（status='skipped'）并留痕。

    `dedup` 为去重依据（`dedup_of_seq` / `source_comment_id` / `comment_id` /
    `content_hash` / `window_seconds` / `ts`）：summary 显式携带源评论 id 与原事件
    seq 供事件详情直接审计，payload 仅保存 `_dedup` 依据，不复制完整 webhook 体。
    """
    source_comment_id = str(dedup.get("source_comment_id") or "")
    duplicate_comment_id = str(dedup.get("comment_id") or "")
    content_hash = str(dedup.get("content_hash") or "")
    dedup_of_seq = int(dedup.get("dedup_of_seq") or 0)
    evidence = (f"重复评论已去重（源评论 id={source_comment_id or '?'}, "
                f"原事件 seq={dedup_of_seq}）")
    payload = {
        "_dedup": {
            "deduped": True,
            "reason": DUPLICATE_COMMENT_CONTENT_REASON,
            "content_hash": content_hash,
            "comment_id": duplicate_comment_id,
            "source_comment_id": source_comment_id,
            "dedup_of_seq": dedup_of_seq,
            "window_seconds": float(dedup.get("window_seconds") or 0),
            "ts": float(dedup.get("ts") or comment_dedup_now()),
        }
    }
    _seq = 0
    _org_id_pre = _resolve_org_id_before_lock(repo_key)
    if _org_id_pre is None:
        return 0
    with db_lock:
        try:
            c = db.cursor()
            _seq = _insert_event_row(
                c, repo_key, event_type, title, issue_id, agent_type, source, actor,
                evidence, payload, "skipped", DUPLICATE_COMMENT_CONTENT_REASON, scene_id,
                entity_type, "", "", org_id=_org_id_pre)
            db.commit()
        except Exception as e:
            log.warning(f"append_comment_dedup_event failed: {e}")
            with contextlib.suppress(Exception):
                db.rollback()
            return 0
    append_skipped_event(
        repo_key, event_type, DUPLICATE_COMMENT_CONTENT_REASON,
        detail=(f"comment_id={duplicate_comment_id or '?'} "
                f"dedup_of_seq={dedup_of_seq} "
                f"source_comment_id={source_comment_id or '?'} "
                f"content_hash={content_hash}"),
        issue_id=issue_id)
    return _seq


def record_a2a_resolution_failure(repo_key: str, *, error: dict, repository: str = "",
                                  issue_id: str = "", issue_number: str = "",
                                  agent_type: str = "", actor: str = "",
                                  context: str = "", idempotency_key: str = "",
                                  fingerprint: str = "") -> int:
    """Issue #4091：A2A 目标仓解析/上游探测失败 → 事件终态 ``failed``（可回读）。

    事故背景：解析失败与上游 404 被 ``defer to downstream`` 吞成「已交给下游」，
    调用方拿不到 404、拿不到错误码，下游从未收到事件 → 跨仓交办静默丢失
    （grape-skills#4797）。本函数是「解析失败 / 上游 404」两条失败的**唯一落点**：

    - ``status=failed``（终态，`completed_at` 由 append_event 同事务写入）；
    - payload 携带 ``error_code`` / ``repo_key`` / ``attempted_keys`` /
      ``resolution_source``，调用方与运维都能从事件表直接回读原因；
    - ``idempotency_key`` **只进 payload 诊断，不占用 events 幂等列**（审查 Required）：
      瞬时失败（上游不可达 / managed_repos 读口故障）同键重试不得被自己刚写的
      ``failed`` 行拦住——否则运维补登记后原始交办永久无法重派。同键重放的终态
      语义仍由调用方幂等命中查询决定，失败留痕不参与唯一索引。

    返回事件 seq（0 = 落库失败，调用方仍须返回结构化错误，不得吞掉）。
    """
    err = dict(error or {})
    code = str(err.get("error_code") or "")
    attempted = [str(k) for k in (err.get("attempted_keys") or []) if str(k)]
    resolved_key = str(err.get("repo_key") or "")
    # 事件归属键：优先解析出的键，其次尝试键，最后退回仓库名（不得写空 repo_key 行）
    row_repo_key = str(repo_key or resolved_key or repository or "").strip()
    _issue_number = str(issue_number or "").lstrip("#")
    if not issue_id and _issue_number:
        issue_id = f"#{_issue_number}"
    payload = {
        "a2a_trace": True,
        "a2a_failure": "target_resolution",
        "error_code": code,
        "repo_key": resolved_key or row_repo_key,
        "attempted_keys": attempted,
        "resolution_source": str(err.get("resolution_source") or ""),
        "repository": str(repository or ""),
        "issue_number": _issue_number,
        "fingerprint": fingerprint,
        "idempotency_key": idempotency_key,
        "context": context[:500],
    }
    result = f"{code or 'A2A_TARGET_RESOLUTION_FAILED'}: A2A 目标仓库解析/探测失败，本次交办未派发"
    if attempted:
        result += f"（attempted_keys={attempted}）"
    return append_event(
        repo_key=row_repo_key, event_type="a2a_event",
        title=f"A2A 目标仓解析失败: {code or 'unknown'}",
        issue_id=issue_id, source="a2a", agent_type=agent_type or "",
        actor=actor or "",
        summary=(f"A2A target resolution failed: code={code} "
                 f"repo_key={resolved_key or row_repo_key} "
                 f"resolution_source={payload['resolution_source'] or 'none'}")[:200],
        payload=payload, status="failed", result=result,
        # 失败留痕不占幂等键（审查 Required）：同键重试不被自己的 failed 行拦死。
        # 原始调用方键只保留在 payload.idempotency_key 供诊断/回读。
        idempotency_key="")


# ====== Issue #2508：终态 a2a 事件投递去重 ======
def _non_replayable_task_statuses() -> tuple:
    """不可重放的任务终态：以 ``service.TASK_TERMINAL_STATUSES`` 为单源，
    显式排除 failed/timeout_failed/blocked（保持既有失败重试语义）。

    Issue #4412（QA 复评 Required）：blocked 与 failed/timeout_failed 同属
    「需人工修复后重试」的失败终态，不能列为不可重放终态——否则 A2A 投递侧
    会把 blocked 任务的重投静默 skipped，阻断 Spec「可一键重试」。
    """
    from src.domains.runtime.engine.service import TASK_TERMINAL_STATUSES
    return tuple(s for s in TASK_TERMINAL_STATUSES
                 if s not in ("failed", "timeout_failed", "blocked"))


# Issue #2508 review: named bounds for the content fingerprint, each with a
# reason, instead of bare numbers inside the hash expression.
# - context prefix: the A2A payload caps context at 500 chars; 400 keeps the
#   leading, differentiating part while leaving room for pr_number.
# - digest length: CONTENT_KEY_DIGEST_CHARS, defined near the #3444 dedup
#   section above (comment_content_fingerprint uses it earlier in this file).
CONTENT_CONTEXT_MAX_CHARS = 400


def _content_key(payload: dict) -> str:
    """请求内容指纹（Issue #2508 review）：context + pr_number 的摘要。

    fingerprint 只按 repo|issue|agent 派生，同一节点同一天的所有交办都相同，
    单靠它 + 时间窗会把「打回后几分钟内的正常再交办」误判成重投。content_key
    把本轮请求的实际内容带进来：内容不同 = 新的一轮交办，不拦。
    """
    import hashlib as _hashlib
    if not isinstance(payload, dict):
        return ""
    raw = (f"{str(payload.get('context') or '')[:CONTENT_CONTEXT_MAX_CHARS]}"
           f"|{str(payload.get('pr_number') or '')}")
    return _hashlib.sha1(raw.encode()).hexdigest()[:CONTENT_KEY_DIGEST_CHARS]


def _completed_within(completed_at: str, window_s: int) -> bool:
    """completed_at 是否落在最近 window_s 秒内（Issue #2508 review）。"""
    if window_s <= 0:
        return False
    raw = str(completed_at or "").strip()
    if not raw:
        return False
    from datetime import datetime, timezone
    dt = None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() <= window_s


def find_terminal_event_replay(repo_key: str, event_seq: int = 0,
                               idempotency_key: str = "",
                               fingerprint: str = "",
                               exclude_seq: int = 0,
                               agent_type: str = "", issue_id: str = "",
                               content_key: str = "",
                               fingerprint_window_s: int | None = None) -> dict:
    """投递前「事件终态 + 关联任务终态」双检（Issue #2508）。

    以 ``(repo_key, event_seq)`` 为主键，``idempotency_key`` 作为无 seq 时的补充
    查询维度（复用既有 ``find_event_by_idempotency_key``）；``exclude_seq`` 用于
    排队 drain 排除排队事件自身、只匹配更早的同幂等键事件。命中 completed/
    cancelled 的任一终态即返回结构化命中信息，调用方据此静默跳过投递并写
    ``event_skipped(reason=terminal_event_replay)`` 审计。

    failed/timeout 的重试语义约束：本函数仅把 completed/cancelled 视为「不可
    重放终态」（任务口径由 ``service.TASK_TERMINAL_STATUSES`` 显式排除
    failed/timeout_failed/blocked）；failed/timeout/blocked 返回空 dict，保持
    失败/阻塞任务修复后的重试链路不变（Issue #4412）。
    ``fingerprint`` 默认仅用于审计明细，不作为唯一命中键（它是 repo+issue+agent 维度
    的请求指纹，跨轮次稳定，单靠它会误杀合法的下一轮交办）。

    Issue #2508 review：调度层重投时可能生成**新的 seq** 且 payload 里
    ``idempotency_key`` 为空（线上事故即此形态），(repo, seq) 主键与幂等键两个维度
    都失配 → 闸门漏。补一条内容维度：同 repo + 同 issue + 同节点 + 同 fingerprint
    且前一条事件在 ``fingerprint_window_s`` 秒内已 completed/cancelled，视为同一
    次投递的重放。窗口默认 180 秒，``GRAPE_REPLAY_FP_WINDOW=0`` 可关闭；事故间隔约 176 秒，
    窗口取 180 才能覆盖该形态，误杀面已由 content_key 收窄。
    """
    from src.api.pipeline_constants import REPLAY_BLOCKING_EVENT_STATUSES
    if not repo_key:
        return {}
    try:
        _seq = int(event_seq or 0)
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _seq, _exclude = 0, 0

    row = None
    _fp_hit = False
    with db_lock:
        try:
            c = db.cursor()
            if _seq > 0 and _seq != _exclude:
                c.execute(
                    "SELECT seq, status, payload FROM events WHERE repo_key=? AND seq=? LIMIT 1",
                    (repo_key, _seq))
                row = c.fetchone()
            if not row and idempotency_key:
                if _exclude:
                    # 排队事件自身即最新同键行，需显式排除后匹配更早的行。
                    c.execute(
                        "SELECT seq, status, payload FROM events WHERE repo_key=? "
                        "AND idempotency_key=? AND seq<>? ORDER BY seq DESC LIMIT 1",
                        (repo_key, idempotency_key, _exclude))
                    row = c.fetchone()
                else:
                    _hit = find_event_by_idempotency_key(repo_key, idempotency_key)
                    if _hit:
                        row = (_hit["seq"], _hit["status"], _hit.get("payload") or "")
            if not row:
                return {}
            _hit_seq, _status, _payload_raw = row[0], str(row[1] or ""), row[2]
            c.execute(
                "SELECT status FROM agent_tasks WHERE event_seq=? "
                "ORDER BY created_at DESC LIMIT 1", (_hit_seq,))
            _task_row = c.fetchone()
            # Issue #2508 review: the target event itself is usually the one being
            # delivered (still running), so the content dimension only applies when
            # neither the event nor its task is a non-replayable terminal.
            _task_now = str((_task_row[0] if _task_row else "") or "")
            _replayable_now = (
                str(_status) not in REPLAY_BLOCKING_EVENT_STATUSES
                and (not _task_now or _task_now not in _non_replayable_task_statuses()))
            # content_key 为空表示调用方没有内容维度可比较：此时不按 fingerprint 拦，
            # 宁可漏一次重投，也不能误杀正常交办（fingerprint 不含轮次）。
            if (_replayable_now and fingerprint and agent_type and issue_id and content_key):
                import os as _os
                _win = fingerprint_window_s
                if _win is None:
                    try:
                        _win = int(_os.environ.get("GRAPE_REPLAY_FP_WINDOW", "180"))
                    except (TypeError, ValueError):
                        _win = 180
                if _win > 0:
                    c.execute(
                        "SELECT seq, status, payload, completed_at FROM events "
                        "WHERE repo_key=? AND event_type='a2a_event' AND agent_type=? "
                        "AND issue_id=? AND seq<>? AND status IN ('completed','cancelled') "
                        "AND payload LIKE ? ORDER BY seq DESC LIMIT 1",
                        (repo_key, agent_type, issue_id, _hit_seq, f"%{fingerprint}%"))
                    _fp_row = c.fetchone()
                    _fp_payload = {}
                    if _fp_row:
                        try:
                            _fp_payload = json.loads(_fp_row[2] or "{}")
                        except Exception:
                            _fp_payload = {}
                    if (_fp_row
                            and _completed_within(_fp_row[3], _win)
                            and _content_key(_fp_payload) == content_key):
                        _fp_hit = True
                        _hit_seq, _status, _payload_raw = (
                            _fp_row[0], str(_fp_row[1] or ""), _fp_row[2])
                        c.execute(
                            "SELECT status FROM agent_tasks WHERE event_seq=? "
                            "ORDER BY created_at DESC LIMIT 1", (_hit_seq,))
                        _task_row = c.fetchone()
        except Exception as e:
            log.warning(f"find_terminal_event_replay query failed seq={event_seq}: {e}")
            return {}

    _task_status = str((_task_row[0] if _task_row else "") or "")
    _event_terminal = _status in REPLAY_BLOCKING_EVENT_STATUSES
    _task_terminal = bool(_task_status) and _task_status in _non_replayable_task_statuses()
    if not (_event_terminal or _task_terminal):
        return {}

    _payload = {}
    try:
        _payload = json.loads(_payload_raw or "{}")
    except Exception:
        _payload = {}
    if not isinstance(_payload, dict):
        _payload = {}
    return {
        "seq": int(_hit_seq or 0),
        "status": _status,
        "reason": "fingerprint_window" if _fp_hit else "terminal_event_replay",
        "task_status": _task_status,
        "event_terminal": _event_terminal,
        "task_terminal": _task_terminal,
        "fingerprint": str(_payload.get("fingerprint") or fingerprint or ""),
        "idempotency_key": str(_payload.get("idempotency_key") or idempotency_key or ""),
    }


def mark_event_reissue(seq: int, reissue: bool = True) -> bool:
    """给事件 payload 打人工重派 reissue 标记（Issue #2508）。

    仅由 redispatch 调用；用于让重派链路显式声明「本次为人工重放」，避免被
    终态投递去重误拦。不改变 ``reset_event_terminal`` 仅限人工重派的语义。
    """
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return False
    if _seq <= 0:
        return False
    with db_lock:
        try:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=? LIMIT 1", (_seq,))
            row = c.fetchone()
            if not row:
                return False
            try:
                _payload = json.loads(row[0] or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            from src.api.pipeline_constants import REISSUE_EVENT_PAYLOAD_KEY
            _payload[REISSUE_EVENT_PAYLOAD_KEY] = bool(reissue)
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(_payload, ensure_ascii=False), _seq))
            db.commit()
            return True
        except Exception as e:
            log.warning(f"mark_event_reissue failed seq={seq}: {e}")
            return False


def mark_event_redispatch_of(seq: int, original_seq: int = 0) -> bool:
    """在事件 payload 打上人工重派痕迹（Issue #2432 review）。

    与 ``_reissue`` 分开：``_reissue`` 是投递闸门的放行标记（会让该事件永久可重放），
    ``redispatch_of`` 只表示「这一轮失败之后有人重派过」，供失败通知的周期判定使用，
    不影响任何投递判定。
    """
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return False
    if _seq <= 0:
        return False
    with db_lock:
        try:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (_seq,))
            row = c.fetchone()
            if not row:
                return False
            try:
                _p = json.loads(row[0] or "{}")
            except Exception:
                _p = {}
            if not isinstance(_p, dict):
                _p = {}
            _p["redispatch_of"] = int(original_seq or _seq)
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(_p, ensure_ascii=False), _seq))
            db.commit()
            return True
        except Exception as e:
            log.warning(f"mark_event_redispatch_of failed seq={seq}: {e}")
            return False


def is_event_reissue(seq: int) -> bool:
    """事件是否携带人工重派 reissue 标记（Issue #2508）。"""
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return False
    if _seq <= 0:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=? LIMIT 1", (_seq,))
            row = c.fetchone()
        if not row:
            return False
        _payload = json.loads(row[0] or "{}")
        from src.api.pipeline_constants import REISSUE_EVENT_PAYLOAD_KEY
        return bool(isinstance(_payload, dict) and _payload.get(REISSUE_EVENT_PAYLOAD_KEY))
    except Exception:
        return False


def parse_agent_output_json(final_text: str) -> dict | None:
    """从 final_text 提取结构化 JSON 产出块（鲁棒解析，兼容 ACP chunk 损坏）。

    返回含 actions/conclusion/artifacts/next_step/issue_summary/test_evidence 任一字段的 dict，否则 None。
    （test_evidence：#4419 结构化测试证据——仅带该字段的产出此前被 gate 静默丢弃，
    QA/PR 回帖不渲染且无提示，验收真缺陷修复。）
    """
    if not final_text:
        return None
    import re as _re, json as _json

    # Step 0: 去 markdown code fence
    _clean = final_text.replace("```json", "").replace("```", "")

    # Step 1: 定位 JSON 块 — 优先用 {"actions" 模式，降级用正则
    m = _re.search(r'\{\s*"actions"', _clean)
    if m:
        raw = _clean[m.start():]
        # 去掉尾部非 JSON 标记
        for marker in ('[PREMATURE_END_TURN]', '\n---', '\n\n['):
            idx = raw.rfind(marker)
            if idx > 0:
                raw = raw[:idx]
    else:
        # 降级：旧正则
        m2 = _re.search(r"\{.*\}", _clean, _re.S)
        if not m2:
            return None
        raw = m2.group(0)

    # Step 2: 修复断裂字段名（\n 在字段名中间，如 "con\nclusion"）
    for field in _KNOWN_OUTPUT_FIELDS:
        for i in range(1, len(field)):
            broken = field[:i] + '\n' + field[i:]
            if broken in raw:
                raw = raw.replace(broken, field)

    # Step 3: 修复换行（字符串外去 \n，字符串内裸 \n 转义为 \n）
    raw = _fix_json_newlines(raw)

    # Step 4: 补闭合 } 如果缺失
    raw = _ensure_json_closed(raw)

    # Step 5: 直接解析
    try:
        obj = _json.loads(raw)
        if _is_valid_output(obj):
            return obj
    except Exception:
        pass

    # Step 6: compact 兜底（去所有非字符串内空白后解析）
    compact = _strip_non_string_ws(raw)
    try:
        obj = _json.loads(compact)
        if _is_valid_output(obj):
            return obj
    except Exception:
        pass

    return None


_KNOWN_OUTPUT_FIELDS = ("actions", "conclusion", "artifacts", "next_step", "issue_summary", "test_evidence")


def _is_valid_output(obj) -> bool:
    return isinstance(obj, dict) and any(k in obj for k in _KNOWN_OUTPUT_FIELDS)


def _fix_json_newlines(json_str: str) -> str:
    """去掉 JSON 中非字符串值内的换行符，字符串内的裸 \\n 转义为 \\\\n。"""
    result = []
    in_string = False
    escape = False
    for ch in json_str:
        if escape:
            result.append(ch)
            escape = False
            continue
        if ch == '\\':
            result.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            result.append(ch)
            continue
        if ch == '\n':
            if in_string:
                result.append('\\n')
            continue
        result.append(ch)
    return "".join(result)


def _ensure_json_closed(json_str: str) -> str:
    """如果 JSON 缺少闭合 }，按括号深度补上（忽略字符串内的 {{ }}）。"""
    s = json_str.rstrip()
    if s.endswith('}'):
        return s
    depth = 0
    in_string = False
    escape = False
    for ch in s:
        if escape:
            escape = False
            continue
        if ch == '\\':
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
    if depth > 0:
        s += '}' * depth
    return s


def _strip_non_string_ws(json_str: str) -> str:
    """去掉 JSON 中所有非字符串内的空白（最终兜底）。"""
    result = []
    in_string = False
    escape = False
    for ch in json_str:
        if escape:
            result.append(ch)
            escape = False
            continue
        if ch == '\\':
            result.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            result.append(ch)
            continue
        if ch in ' \t\n\r' and not in_string:
            continue
        result.append(ch)
    return "".join(result)


def _extract_tool_command(t) -> str:
    """从 tool_use 项中安全提取 command 字符串。

    input 可能是 dict（标准）、str（hermes JSON 解析结果）、或其他类型。
    hermes.py:132 json.loads 成功时可能返回 str 而非 dict，需兼容。
    """
    if not isinstance(t, dict):
        return ""
    inp = t.get("input", {})
    if isinstance(inp, dict):
        return str(inp.get("command", ""))
    if isinstance(inp, str):
        return inp
    return str(inp)


def evaluate_agent_output(agent_type: str, tool_uses: list, final_text: str) -> tuple:
    """判定 Agent 是否有明确答复产出，返回 (has_output: bool, result: str)

    tool_uses: stream_runtime 产生的 tool_use 事件输入列表（含 bash 命令）
    final_text: Agent 最终答复文本
    优先解析末尾 JSON 块（结构化产出契约）；失败走现有正则降级。
    """
    # 结构化产出优先（M1）：final_text 末尾 JSON 块
    out = parse_agent_output_json(final_text)
    if out:
        conclusion = out.get("conclusion", "")
        if conclusion:
            return True, conclusion

    text = final_text or ""
    has_output = False
    result = ""

    # 通用：final_text 含 GitCode 产出链接或 PR 引用
    import re
    if re.search(r'(merge_requests|pull/[^/]+/merge_requests|/pulls?)/?\d+', text):
        m = re.search(r'(?:merge_requests|/pulls?)/?(\d+)', text)
        pr_num = m.group(1) if m else "?"
        result = f"创建/涉及了 PR #{pr_num}"
        has_output = True
        return has_output, result
    if re.search(r'/issues/\d+', text):
        m = re.search(r'/issues/(\d+)', text)
        issue_num = m.group(1) if m else "?"
        result = f"涉及/创建了 Issue #{issue_num}"
        has_output = True
        return has_output, result
    # PR #N 文本引用（如"PR #5 已创建"、"PR #4 已修复"），不依赖 URL 格式
    m = re.search(r'PR\s*#\s*(\d+)', text)
    if m:
        result = f"创建/涉及了 PR #{m.group(1)}"
        has_output = True
        return has_output, result

    # 按 agent_type 判定
    if agent_type == "coding":
        # 检测创建 PR 的写操作
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            if "POST" in cmd.upper() and ("pulls" in cmd or "merge_requests" in cmd):
                result = "提交了代码变更（PR）"
                has_output = True
                break
    elif agent_type == "issue":
        # issue skill 的最终步骤是"必须回复评论"——final_text 非空即视为已处理（有答复产出）
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            upper = cmd.upper()
            if "POST" in upper and ("/comments" in cmd or "labels" in cmd):
                result = "对 Issue 执行了写操作（评论/标签）"
                has_output = True
                break
        if not has_output:
            # 处理结论关键词（宽松匹配"需重大修改"等变体；排除纯思考过程）
            if re.search(r'(评论已|已回复|已处理|invalid|标记|关闭|打标签|已创建|审查结论|分类为|已发布|已完成)', text):
                result = text.strip()[:200]
                has_output = True
            elif text.strip() and len(text.strip()) > 50 and re.search(r'(#\d+|issue|Issue|标题)', text):
                result = text.strip()[:200]
                has_output = True
    elif agent_type in ("qa", "pr"):
        # pr skill 强制"发送评论是最终步骤"——final_text 非空即视为审查完成（有答复产出）
        # tool_use 检测发布审查评论的写操作作为补充
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            if "POST" in cmd.upper() and ("comments" in cmd or "pulls" in cmd or "issues" in cmd):
                result = "发布了审查评论"
                has_output = True
                break
        if not has_output:
            # 审查结论关键词（宽松匹配"需重大修改"等变体）
            if re.search(r'(审查通过|审查结论|审查完成|需.+修改|发现问题|代码审查|评论已发布|检查项|审查报告)', text):
                result = "输出了审查结论"
                has_output = True
            elif text.strip() and len(text.strip()) > 50:
                # 兜底：pr skill 最终步骤是发送评论，有实质答复即视为产出
                result = "完成了 PR 审查"
                has_output = True
    elif agent_type == "sre":
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            if "DEPLOY" in cmd.upper() or ("POST" in cmd.upper() and "deploy" in cmd.lower()):
                result = "执行了部署/构建操作"
                has_output = True
                break
    elif agent_type == "vod":
        if re.search(r'/issues/\d+', text):
            m = re.search(r'/issues/(\d+)', text)
            result = f"创建了 Issue #{m.group(1) if m else '?'}"
            has_output = True
        if not has_output:
            for t in tool_uses:
                cmd = _extract_tool_command(t)
                if "POST" in cmd.upper() and ("/comments" in cmd or "labels" in cmd):
                    result = "对 Issue 执行了写操作（评论/标签）"
                    has_output = True
                    break

    return has_output, result



def _status_label(status: str) -> str:
    """终态状态的人类可读标签（#1503 后到原因合并用）。"""
    return {"completed": "已完成", "failed": "失败", "cancelled": "已终止"}.get(status, status)


def mark_issue_failed_after_event(repo_key: str, issue_id: str, seq: int,
                                  agent_type: str = "") -> None:
    """Issue #4238：失败终态回写需求（无其它在跑节点时 issue.status -> failed）。

    通知与状态回写分离：通知去重/失败都不影响状态口径，异常只记日志。
    单源胶水：event_store 与 event_pipeline 的失败终态路径共用本函数，避免重复实现。

    Issue #6587：failed 终态化前先落事件侧可见回执（验收③，IM 由
    ``_notify_pipeline_failure`` 另路补充），消除「只能靠外部巡检发现」的静默失败。
    未消费产物守卫在收割/回填路径（``reconcile_failed_issue_statuses``）执行——即时
    派发失败自带 QA 重试链，不在此挂起，避免打断既有恢复机制。
    """
    try:
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        record_terminal_receipt(repo_key, issue_id, agent_type, seq, kind="failed")
    except Exception as e:  # noqa: BLE001 - 回执失败不阻断失败回写
        log.warning(f"Pipeline failed receipt failed seq={seq}: {e}")
    try:
        from src.domains.runtime.issues_center import mark_issue_failed_if_no_active_nodes
        mark_issue_failed_if_no_active_nodes(repo_key, issue_id, int(seq or 0))
    except Exception as e:
        log.warning(f"Pipeline issue failed writeback failed seq={seq}: {e}")


def resume_issue_after_completed_event(repo_key: str, issue_id: str, seq: int,
                                       agent_type: str = "") -> None:
    """把停在 failed 的需求恢复为 processing。

    与 :func:`mark_issue_failed_after_event` 对称：节点失败把需求置为 failed，
    该节点随后完成必须把状态拉回，否则卡片停在失败态而流水线已经推进。
    判据（该节点最新流水线事件）与状态翻转由
    :func:`resume_issue_from_failed_on_latest_event` 在同一条 UPDATE 内完成；
    该函数自吞异常并记日志，已完成终态不受影响。
    """
    from src.domains.runtime.issues_center import (
        resume_issue_from_failed_on_latest_event)
    resume_issue_from_failed_on_latest_event(repo_key, issue_id, seq, agent_type)


# 向后兼容旧私有名（历史测试/代码引用）。
_mark_issue_failed_after_event = mark_issue_failed_after_event


def _notify_pipeline_failure(repo_key: str, issue_id: str, agent_type: str, seq: int) -> None:
    """Issue #2432：失败终态触发飞书群通知（异步、异常不阻断主流程）。

    去重按「需求+节点」并绑定节点状态周期：同一节点上一终态仍为 failed 时
    视为同一失败周期，不重复通知；节点恢复（completed/cancelled）后再次失败会重新通知。
    通知失败只记日志，绝不影响终态写入与流水线主流程。
    Issue #5206：携带事件 result 作为失败原因，skill_mismatch 族额外附修复指引。
    """
    try:
        from src.domains.runtime.pipeline_failure_notify import notify_node_failure
        _reason = ""
        try:
            with db_lock:
                c = db.cursor()
                c.execute("SELECT result FROM events WHERE seq=?", (int(seq or 0),))
                _row = c.fetchone()
            _reason = (_row[0] or "") if _row else ""
        except Exception as _re:
            log.debug(f"Pipeline failure notify reason read failed seq={seq}: {_re}")
        notify_node_failure(repo_key, issue_id, agent_type, seq, reason=_reason)
    except Exception as e:
        log.warning(f"Pipeline failure notify failed seq={seq}: {e}")


def _event_owner_mismatch(actual_repo, actual_issue, expect_repo, expect_issue) -> bool:
    """事件行归属与调用方期望归属是否不符（Issue #6409）。

    期望仓库/Issue 任一为空视为「未声明期望归属」，不做归属判定（兼容历史裸调用）。
    Issue 号按 ``owner_scope_key`` 归一后比较：真实 Issue 容忍 ``#6409`` 与 ``6409``
    的写法差异，PR 订阅伪 id（``#pr_<n>``）保留身份、可区分同仓不同 PR；
    仓库键精确比较。返回 True 表示不符，调用方据此拒绝写入并告警。
    """
    try:
        _exp_issue = owner_scope_key(expect_issue) if expect_issue else ""
    except Exception:
        _exp_issue = str(expect_issue or "").strip()
    if not (expect_repo and _exp_issue):
        return False
    if str(actual_repo or "") != str(expect_repo or ""):
        return True
    try:
        _act_issue = owner_scope_key(actual_issue or "") if actual_issue else ""
    except Exception:
        _act_issue = str(actual_issue or "").strip()
    return _act_issue != _exp_issue


def _completion_check_messages(c, seq: int, task_id: str = "", agent_logs=None) -> list:
    """取本次失败的 task_messages（回退 agent_logs）供收尾调用检查。

    复用调用方已持有的游标 ``c``（同一连接/事务），避免在事件终态锁内嵌套获取
    ``db_lock``。优先按 ``task_id`` 查 task_messages；缺省时按 ``event_seq`` 关联
    找回任务；两类来源都为空时返回空列表（调用方据此不判定，防止误报）。
    """
    _tid = str(task_id or "").strip()
    if not _tid and seq:
        try:
            row = c.execute(
                "SELECT id FROM agent_tasks WHERE event_seq=? LIMIT 1", (seq,)).fetchone()
            _tid = str(row[0] or "") if row else ""
        except Exception as e:  # noqa: BLE001 - 归因增强不得影响失败落库
            log.debug(f"completion check task lookup failed seq={seq}: {e}")
    if _tid:
        try:
            rows = c.execute(
                "SELECT type, content, input_json, actor FROM task_messages "
                "WHERE task_id=? ORDER BY seq", (_tid,)).fetchall()
            if rows:
                return [{"type": r[0], "content": r[1] or "",
                         "input_json": r[2] or "",
                         "actor": (r[3] if len(r) > 3 else "agent") or "agent"}
                        for r in rows]
        except Exception as e:  # noqa: BLE001 - 表缺失/查询失败时回退日志
            log.debug(f"completion check task_messages read failed task={_tid}: {e}")
    # #4366：生产日志写 grape_t_event_agent_logs 子表，旧列 events.agent_logs 存量置 NULL。
    # 回退必须两者都读：子表是权威结构（type/data），旧列兼容 direct 路径的 {time,type,msg}。
    legacy_items = []
    try:
        row = c.execute("SELECT agent_logs FROM events WHERE seq=?", (seq,)).fetchone()
        legacy_items = _agent_logs_from_legacy_items(row[0] if row else None)
    except Exception as e:  # noqa: BLE001 - 旧列解析失败等同于无日志
        log.debug(f"completion check agent_logs read failed seq={seq}: {e}")
    sub_items = list(agent_logs) if agent_logs else []
    try:
        rows = c.execute(
            f"SELECT idx, type, ts, data, truncated FROM {EVENT_AGENT_LOGS_TABLE} "
            "WHERE event_seq=? ORDER BY idx", (seq,)).fetchall()
        sub_items.extend(_agent_log_row_item(r) for r in rows)
    except Exception as e:  # noqa: BLE001 - 子表缺失/读取失败时只用旧列
        log.debug(f"completion check agent_event_logs read failed seq={seq}: {e}")
    return _merge_completion_logs(legacy_items, sub_items)


def _merge_completion_logs(legacy_items: list, sub_items: list) -> list:
    """合并旧列与子表日志并去重：旧列在前、子表在后（保持时间序）。

    与 ``get_agent_logs`` 共用条目形态，但去重键额外包含 ``msg``——direct 旧列
    条目只有 ``{time,type,msg}``，不带 ``data``，不能按 ``data`` 判重。
    """
    seen = set()
    merged = []
    for item in list(legacy_items) + list(sub_items):
        if not isinstance(item, dict):
            item = {"type": "log", "data": item}
        payload = item.get("data")
        if payload is None:
            payload = item.get("msg")
        try:
            payload_key = json.dumps(payload, ensure_ascii=False, default=str,
                                     sort_keys=True)
        except Exception:
            payload_key = str(payload)
        key = (str(item.get("type") or "log"),
               str(item.get("ts") or item.get("time") or ""), payload_key)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def update_event_status(seq: int, status: str, result: str = "", exit_code: int = None,
                        failure_info: dict = None, repo_key: str = "", issue_id: str = ""):
    """更新事件状态（含终态保护）。

    幂等保护：已终态（completed/failed/cancelled）的事件不允许被其他终态覆盖。
    - 已 completed 的事件不允许被 failed 覆盖（防止任务成功后延迟的 failed 信号覆盖结果，
      Issue #130 seq#5304 场景：任务实际成功但事件被错误标记失败）。
    - 已 failed 的事件不允许被 completed 覆盖（防止用户终止后残留进程跑完调 complete 把
      failed 覆盖成 completed，2026-08-24 seq#2488 实例）。
    - 非终态（running/dispatched）→终态或非终态→非终态的更新不受限制。

    Issue #476：终态 failed 非空 result 防御。裸调用（只传 status="failed"）历史上产生
    "无头失败"（result 空 / exit_code NULL / 无 completed_at），事件列表出现无法解释的红。
    防御规则：
    - 目标 status=failed 且当前 result 为空时，回填 fallback reason + exit_code + completed_at；
    - 调用方显式传 result 时优先使用（不覆盖已存在的非空 result/exit_code/completed_at）。
    - failed 之外的状态（completed/cancelled/running/dispatched）不受影响，保持原语义。
    Issue #3433：failed 终态写结构化 failure_info（异常类型/失败阶段/报错摘要/runtime/agent）；
    调用方未提供时按 result/exit_code 自动兜底，历史裸调用同样获得可读归因。
    """
    _TERMINAL = ("completed", "failed", "cancelled", "superseded")
    _FALLBACK_REASON = "[E-FAIL-NODIAG] 事件置 failed 但未携带诊断信息（update_event_status 裸调用，见 #476）"
    from datetime import datetime, timezone as _tz
    _notify_repo = _notify_issue = _notify_agent = ""
    # Issue #3927 审查 R1 复审：终态保护与 update_event_complete 共用 event_lock(seq)，
    # 锁序固定 db_lock → event_lock（与 complete 的 _write_guard → event_lock 一致）。
    with db_lock, event_lock(seq):
        try:
            c = db.cursor()
            # Issue #6409：事件终态写入归属守卫。调用方声明期望 (repo_key, issue_id) 时，
            # 与事件行实际归属不符即拒绝并告警，避免结果串入其他 issue/task 的事件。
            # 在 event_lock 内 SELECT 后判定，与同 seq 的终态写互斥，无 TOCTOU。
            if status in _TERMINAL and (repo_key and issue_id):
                c.execute("SELECT repo_key, issue_id FROM events WHERE seq=?", (seq,))
                _owner_row = c.fetchone()
                if not _owner_row:
                    log.warning(f"Event {seq}: ownership guard — event not found, skip "
                                f"{status} write (expect repo={repo_key} issue={issue_id})")
                    return
                _act_repo = _owner_row[0]
                _act_issue = _owner_row[1]
                if _event_owner_mismatch(_act_repo, _act_issue, repo_key, issue_id):
                    log.warning(f"Event {seq}: ownership mismatch — actual "
                                f"repo={_act_repo or ''} issue={_act_issue or ''}, "
                                f"expected repo={repo_key} issue={issue_id}; reject "
                                f"{status} write (Issue #6409)")
                    return
            if status in _TERMINAL:
                c.execute("SELECT status, result FROM events WHERE seq=?", (seq,))
                row = c.fetchone()
                if row and row[0] in _TERMINAL and row[0] != status \
                        and not (status == "superseded" and is_replayable_status(row[0], force=True)):
                    if (result or "").strip():
                        # Issue #1503：后到写入携带非空原因 → 合并进 result，状态保持不变。
                        # 终态保护只挡「状态翻转」，不吞诊断信息：原因（如 worker 后到的
                        # 失败报告）对排障有价值，静默丢弃会造成 result 空的不可解释终态。
                        _cur = (row[1] or "").strip()
                        _late = result.strip()
                        if _late in _cur:
                            _merged = _cur
                        elif _cur:
                            _merged = f"{_cur} | 后到补充({_status_label(status)}): {_late}"
                        else:
                            _merged = _late
                        c.execute("UPDATE events SET result=? WHERE seq=?", (_merged[:200], seq))
                        db.commit()
                        log.info(f"Event {seq}: late {status} write with reason merged into "
                                 f"result, status stays {row[0]} (#1503)")
                    else:
                        log.info(f"Event {seq} already {row[0]}, skip {status} overwrite "
                                 f"(terminal state protection, bare flip)")
                    return
            if status == "failed":
                _has_runtime = _events_column_exists(c, "runtime")
                _runtime_expr = "runtime" if _has_runtime else "''"
                c.execute("SELECT result, exit_code, completed_at, agent_type, repo_key, issue_id, "
                          + _runtime_expr + " FROM events WHERE seq=?", (seq,))
                cur = c.fetchone()
                _need_fallback = not (cur and cur[0])
                _reason = result or (
                    _FALLBACK_REASON if _need_fallback else (cur[0] if cur else _FALLBACK_REASON))
                _exit = exit_code if exit_code is not None else (cur[1] if cur and cur[1] is not None else 1)
                # 归因判定用真实退出码：调用方未传且库里未知时不触发（与
                # update_event_complete 的 None 不判定口径一致），_exit 仅用于展示兜底。
                _check_exit = exit_code if exit_code is not None else (cur[1] if cur else None)
                _completed = (cur[2] if cur and cur[2] else
                              datetime.now(_tz.utc).isoformat())
                _agent_type = (cur[3] or "") if cur else ""
                _repo_key = (cur[4] or "") if cur else ""
                _issue_id = (cur[5] or "") if cur else ""
                _runtime = (cur[6] or "") if cur else ""
                # Issue #3433：failed 终态写结构化失败原因（未提供时按 result/exit_code 兜底）
                _failure_sql = ""
                _failure_param = ()
                if _events_column_exists(c, "failure_info"):
                    _failure_value = finalize_failure_info(
                        failure_info, result=_reason, exit_code=_exit,
                        agent=_agent_type, runtime=_runtime)
                    if _agent_type == "coding":
                        _tc_messages = _completion_check_messages(c, seq)
                        _failure_value = apply_missing_tasks_complete(
                            _failure_value, messages=_tc_messages, exit_code=_check_exit,
                            agent_type=_agent_type)
                        _reason = _annotate_missing_tasks_complete(_reason, _failure_value)
                    _failure_sql = ", failure_info=?"
                    _failure_param = (failure_info_json(_failure_value),)
                # Issue #2432：失败终态落库失败节点名（执行失败/超时/重试耗尽统一走此入口）
                if _events_column_exists(c, "failed_node"):
                    c.execute(
                        "UPDATE events SET status=?, result=?, exit_code=?, completed_at=?, "
                        "failed_node=CASE WHEN ?<>'' THEN ? ELSE failed_node END"
                        + _failure_sql + " WHERE seq=?",
                        (status, _reason, _exit, _completed, _agent_type, _agent_type)
                        + _failure_param + (seq,))
                else:
                    c.execute(
                        "UPDATE events SET status=?, result=?, exit_code=?, completed_at=?"
                        + _failure_sql + " WHERE seq=?",
                        (status, _reason, _exit, _completed) + _failure_param + (seq,))
                if _need_fallback:
                    log.warning(f"Event {seq}: bare failed update, backfilled diagnostic result (#476)")
                _sync_dispatch_receipt_cursor(
                    c, seq, status, result=_reason, failure_info=failure_info)
                _notify_repo, _notify_issue, _notify_agent = _repo_key, _issue_id, _agent_type
            else:
                if status in _TERMINAL:
                    # Issue #1105：completed/cancelled 终态同样强制落 completed_at
                    #（终态⇔completed_at 非空不变量）；已有非空值不覆盖。
                    _now = datetime.now(_tz.utc).isoformat()
                    c.execute(
                        "UPDATE events SET status=?, "
                        "completed_at=CASE WHEN completed_at IS NULL OR completed_at='' "
                        "THEN ? ELSE completed_at END WHERE seq=?",
                        (status, _now, seq))
                else:
                    c.execute("UPDATE events SET status=? WHERE seq=?", (status, seq))
                _sync_dispatch_receipt_cursor(
                    c, seq, status, result=result, failure_info=failure_info)
            db.commit()
        except Exception as e:
            log.warning(f"Failed to update event {seq}: {e}")
    # Issue #2432：失败终态通知（锁外执行，通知内部会再次读库，避免嵌套加锁）
    if status == "failed" and _notify_repo:
        mark_issue_failed_after_event(_notify_repo, _notify_issue, seq, _notify_agent)
        _notify_pipeline_failure(_notify_repo, _notify_issue, _notify_agent, seq)
    if status in _TERMINAL:
        # 释放活跃守卫（独立 db_lock；避免在临界区内嵌套获取非可重入锁）
        _release_guard_by_seq(seq)
        # Issue #1667：终态 → 自动派发排队在其后的 A2A handoff
        _drain_a2a_queue_after_terminal(seq)




#: Issue #5434：持锁调用方触发的 drain 卸载到独立单线程执行器。
#: 单线程保证本执行器内 drain/派发串行；跨线程并发由抢占 UPDATE 保证同一 seq 只派发
#: 一次，且该线程不持有调用方的 db_lock——等到锁释放后再补派，派发不再压在锁内。
_DRAIN_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="a2a-drain")


def _submit_deferred_drain(seq: int) -> None:
    try:
        _DRAIN_EXECUTOR.submit(_drain_deferred, seq)
    except Exception as e:  # noqa: BLE001 - 卸载失败不能影响终态写入
        log.warning(f"A2A queue drain deferred submit failed seq={seq}: {e}")


def _drain_deferred(seq: int) -> None:
    """在独立后台线程执行 drain（用于调用方持锁、不能内联派发的场景）。

    Issue #5434 复审：原名 ``_drain_a2a_queue_after_terminal_no_lock`` 语义误导
    （实际只是避免复用调用方线程/锁，并非「无锁」）；改为表达「延迟 drain」。
    """
    try:
        from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a
        drain_queued_a2a(seq)
    except Exception as e:  # noqa: BLE001
        log.warning(f"A2A queue drain deferred failed seq={seq}: {e}")


def _drain_a2a_queue_after_terminal(seq: int) -> None:
    """Issue #1667：事件终态后触发 A2A 排队派发（失败不影响终态写入）。

    审查修复④（阻塞/递归）：
    - 有运行中的事件循环（FastAPI 异步路径）→ 卸载到线程池执行，终态写入不再
      被网络派发阻塞，也不在异步上下文里新建事件循环；
    - 无事件循环（脚本/同步 worker/测试）：
        * 调用方仍持 db_lock（Issue #5434 巡检判死路径）→ 卸载到独立后台线程，
          等锁释放后再补派，绝不在持锁线程内联派发；
        * 否则同步执行，保持确定性；
    - 派发本身用**短锁**（event_pipeline._A2A_DRAIN_LOCK 仅覆盖取数阶段），不覆盖
      投递。由 _fail_event 触发的二次终态钩子若在本线程再次 drain，由线程级重入
      标记（event_pipeline._in_a2a_drain）短路，不靠持锁挡递归；跨线程并发 drain
      的同 seq 唯一性由抢占 UPDATE（rowcount==1）保证。
    """
    try:
        from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a
        try:
            _loop = asyncio.get_running_loop()
        except RuntimeError:
            _loop = None
        if _loop is not None:
            _loop.create_task(asyncio.to_thread(drain_queued_a2a, seq))
        elif db_lock_held():
            _submit_deferred_drain(seq)
        else:
            drain_queued_a2a(seq)
    except Exception as e:
        log.warning(f"A2A queue drain hook failed seq={seq}: {e}")

def _release_guard_by_seq(seq: int) -> None:
    """事件终态 → 按事件的 (repo,issue,agent) 释放对应守卫（仅当前 seq）。"""
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT repo_key, issue_id, agent_type FROM events WHERE seq=? LIMIT 1", (seq,))
            row = c.fetchone()
        if row:
            release_event_guard(row[0], row[1] or "#0", row[2] or "", seq)
    except Exception as e:
        log.warning(f"_release_guard_by_seq failed seq={seq}: {e}")


def reset_event_terminal(seq: int):
    """redispatch 专用：无视终态保护重置事件为 running 并清结构化产出。

    语义：事件被人工重派/重试 → 视为重新处理中，允许重跑成功后 complete_task 写入
    structured_output/result（避免「事件首次 failed 后 redispatch 成功却无法覆盖」）。
    仅 redispatch 调用；普通 complete 仍走 update_event_complete 终态保护。
    Issue #3927 审查 R1：终态解除同样纳入事件维度锁 t_ev:<seq>（db_lock →
    event_lock 锁序与 update_event_complete 的 _write_guard → event_lock 一致），
    防止「重置 running」与「迟到终态写」互不可见地交错。
    """
    with db_lock:
        with event_lock(seq):
            try:
                c = db.cursor()
                c.execute(
                    "UPDATE events SET status='running', exit_code=NULL, completed_at='', "
                    "structured_output=NULL, result='' WHERE seq=?",
                    (seq,))
                db.commit()
            except Exception as e:
                log.warning(f"reset_event_terminal failed seq={seq}: {e}")
    # redispatch：重新抢占守卫（终态时已释放；此处幂等重抢，防重跑期间并发事件滑入）
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT repo_key, issue_id, agent_type FROM events WHERE seq=? LIMIT 1", (seq,))
            row = c.fetchone()
        if row:
            claim_event_guard(row[0], row[1] or "#0", row[2] or "")
            update_event_guard_seq(row[0], row[1] or "#0", row[2] or "", seq)
    except Exception as e:
        log.warning(f"reset_event_terminal re-claim guard failed seq={seq}: {e}")


def update_event_issue_id(seq: int, issue_id: str):
    """回写事件归属 Issue（用于引导主事件 issue_id 预分配后的实际号校准）"""
    with db_lock:
        try:
            c = db.cursor()
            c.execute("UPDATE events SET issue_id=? WHERE seq=?", (issue_id, seq))
            db.commit()
        except Exception as e:
            log.warning(f"Failed to update event issue_id {seq}: {e}")


def update_event_config(seq: int, runtime: str, skill: str, started_at: str):
    """写入执行配置（runtime, skill, started_at）"""
    with db_lock:
        try:
            c = db.cursor()
            c.execute("UPDATE events SET runtime=?, skill=?, started_at=? WHERE seq=?",
                      (runtime, skill, started_at, seq))
            db.commit()
        except Exception as e:
            log.warning(f"Failed to update event config {seq}: {e}")


def _mysql_backend() -> bool:
    """是否 MySQL（云 RDS）后端：池化/每线程连接，单语句事务不共享连接。

    探测失败按 SQLite/单库保守处理（保留进程级短临界区）。
    """
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return _is_mysql_backend()
    except Exception:
        return False


def _write_guard():
    """Issue #3927 审查 R4：终态/payload 短写的按后端锁选择。

    - MySQL：`nullcontext()`——每线程/池化连接，commit 只作用于本线程语句，无锁写安全；
    - SQLite/单库：返回进程级 `db_lock` 短临界区——单条共享连接的 `commit()` 是
      **连接级**语义，会把其他线程未提交的语句一并提交（跨线程事务交错），
      终态与 payload 写必须与其他 event_store 写者互斥（与基线行为一致）。
    """
    if _mysql_backend():
        from contextlib import nullcontext
        return nullcontext()
    return db_lock


# Issue #3927 审查 R2：payload 写失败的可重试标记（同 seq 后续终态短路时自愈补写）。
_pending_payload_guard = threading.Lock()
_pending_payload: set[int] = set()


def _payload_mark_pending(seq: int) -> None:
    with _pending_payload_guard:
        _pending_payload.add(int(seq))


def _payload_is_pending(seq: int) -> bool:
    with _pending_payload_guard:
        return int(seq) in _pending_payload


def _payload_clear_pending(seq: int) -> None:
    with _pending_payload_guard:
        _pending_payload.discard(int(seq))


def pending_payload_count() -> int:
    """待补写 payload 的事件数（观测/测试/巡检用）。"""
    with _pending_payload_guard:
        return len(_pending_payload)


def _write_event_payload_fields(seq: int, agent_logs, structured_output) -> bool:
    """Issue #3927：agent_logs / structured_output 大字段独立短写。

    与终态字段拆事务（终态先行、大字段补齐，读侧已兼容）。序列化（可能是几十 MB
    的 dumps）与 UPDATE 都在 event_lock 内完成（审查 R2：大字段写不再游离在保护
    锁外），但仍**不持进程级全局锁**——MySQL 下无锁并行，SQLite 由外层
    `_write_guard` 短临界区覆盖（审查 R4）。

    Issue #4366 审查 Required/Critical：agent_logs 空值（None/``[]``）不再改写旧列。
    旧实现每次终态都落 ``'[]'``，使迁移 post_check「旧列全 NULL」永不收敛并在每次
    启动重跑清理、把新写入的物化/一致性标注再次置 NULL。只有非空日志（direct 路径
    的终态处理记录）才写旧列，其余交给 append-only 子表。

    返回是否写成功；失败由调用方登记 pending 标记（重复 complete 短路时自愈补写），
    不回滚已落库的终态字段。
    """
    _write_logs = bool(agent_logs)
    _logs_json = None
    if _write_logs:
        try:
            _logs_json = json.dumps(agent_logs, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001 - 大字段脏数据不阻断终态
            log.warning(f"Event {seq}: serialize agent_logs failed: {e}")
            return False
    _structured_json = None
    if structured_output is not None:
        try:
            _structured_json = json.dumps(structured_output, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            log.warning(f"Event {seq}: serialize structured_output failed: {e}")
            return False
    if not _write_logs and _structured_json is None:
        return True
    try:
        c = db.cursor()
        cols = _events_columns(c)
        _sets = []
        _params = []
        if "structured_output" in cols and _structured_json is not None:
            _sets.append("structured_output=?")
            _params.append(_structured_json)
        if _write_logs:
            _sets.append("agent_logs=?")
            _params.append(_logs_json)
        if not _sets:
            return True
        c.execute("UPDATE events SET " + ", ".join(_sets) + " WHERE seq=?",
                  tuple(_params) + (seq,))
        db.commit()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"Event {seq}: write payload fields failed: {e}")
        return False


def update_event_complete(seq: int, status: str, exit_code: int = None,
                          duration: float = None, agent_logs: list = None,
                          completed_at: str = "", result: str = "",
                          structured_output: dict = None,
                          failure_info: dict = None,
                          revive_from_timeout_failed: bool = False,
                          allow_from_takeover: bool = False,
                          task_id: str = "",
                          raise_on_error: bool = False,
                          repo_key: str = "",
                          issue_id: str = ""):
    """写入执行结果（status, exit_code, duration, agent_logs, completed_at, result, structured_output）

    Issue #3927（审查修订）：终态保护锁按**事件维度统一**为 `t_ev:<seq>`（R1）——
    传/不传 task_id 的全部终态写者共用一把锁，`SELECT status → UPDATE` 恢复原子；
    `task_id` 仅作日志/指标归因与同任务附加串行（嵌套在内，锁序无交叉）。
    终态字段 UPDATE 与 agent_logs/structured_output 大字段仍拆两个事务/两次短写，
    但都在 event_lock 内完成（R2：大字段写不再游离在保护锁外；失败登记 pending
    标记，重复 complete 短路时自愈补写）。全程不持 session 全局锁；SQLite/单库
    拓扑由 `_write_guard` 保留进程级短临界区（R4：commit 是连接级语义）。

    幂等保护：终态事件不允许被其他终态覆盖。
    - 已 completed 的事件不允许被 failed 覆盖（防止 complete→fail 竞态）。
    - 已 failed 的事件不允许被 completed 覆盖（防止用户终止后残留进程跑完
      调 complete 把 failed 覆盖成 completed，2026-08-24 seq#2488 实例）。
    - structured_output：完整结构化产出（actions/conclusion/artifacts/next_step/issue_summary），
      weekly-05 起落库替代 event.json seg.output；None 不覆盖旧值。
    - revive_from_timeout_failed（Issue #1071）：**唯一的窄口子**——只允许「兜底超时判死的
      failed 事件」被迟到结果改判 completed。调用方必须是 service.revive_timeout_task，
      它已校验：任务态 timeout_failed、未复活过、在复活窗口内、errors 带兜底超时来源标记、
      结果含完整结构化产出。不传此参数时终态保护与 seq#2488 之后的行为完全一致。
    Issue #1105：completed_at 为空时兜底赋当前时间（终态⇔completed_at 非空不变量）；
    调用方显式传入非空值仍优先使用。
    Issue #1503：终态写入 result 为空时兜底赋「状态默认摘要（含 exit_code）」
    （终态⇔result 非空不变量，消除 seq=55067 类 exit_code=1 但 result 空的静默失败）；
    调用方显式传入非空 result 仍优先使用。与 completed_at 兜底同层收口。
    Issue #3433：status=failed 时落结构化 failure_info（异常类型/失败阶段/报错摘要/
    runtime/agent）；调用方未提供时按 result/exit_code 自动兜底。成功/取消不写该字段。
    Issue #6048 复审 R1：``raise_on_error=True`` 时，写库异常在记录日志后向上抛出
    （默认 False 保持历史「吞异常不中断」语义）；供 `_fail_event` 做重试/补偿判定。
    """
    if not completed_at:
        from datetime import datetime, timezone as _tz
        completed_at = datetime.now(_tz.utc).isoformat()
    _is_terminal = status in ("completed", "failed", "cancelled")
    _agent_type = _repo_key = _issue_id = _runtime = ""
    _terminal_written = False
    # Issue #3927 审查修订：
    # - R1：终态保护统一按事件维度 t_ev:<seq>（所有终态写者共用一把锁）；
    # - R2：payload 写入锁内（不持全局锁）；
    # - R4：SQLite/单库由 _write_guard 保留短临界区（锁序固定：db_lock → event_lock
    #   → task_lock，与 reset_event_terminal 一致，无交叉死锁面）。
    _owner_label = f"complete:{task_id or seq}"
    # Issue #6859：QA 实审 head 的平台锚点回写放在锁外执行，避免嵌套事务提前提交事件写。
    _anchor_writeback = None
    with lock_owner(_owner_label):
        with _write_guard():
            with event_lock(seq):
                with (task_lock(task_id) if task_id else _nullcontext()):
                    try:
                        c = db.cursor()
                        # 检查当前状态：已终态的事件不允许被其他终态覆盖
                        if status == "failed":
                            # Issue #3433：失败原因需带 runtime；老库缺列时降级为空串
                            _runtime_expr = ("runtime" if _events_column_exists(c, "runtime")
                                             else "''")
                            c.execute("SELECT status, agent_type, repo_key, issue_id, "
                                      + _runtime_expr + " FROM events WHERE seq=?", (seq,))
                        else:
                            c.execute("SELECT status, agent_type, repo_key, issue_id "
                                      "FROM events WHERE seq=?", (seq,))
                        row = c.fetchone()
                        # Issue #6409：事件终态写入归属守卫。调用方声明期望 (repo_key, issue_id)
                        # 与事件行实际归属不符即拒绝并告警；在 event_lock 内 SELECT 后判定，
                        # 与同 seq 的终态写互斥，无 TOCTOU。事件行不存在时沿用既有 no-op 语义
                        # （非 event 承载的合成任务会带高位 event_seq），不误判为归属不符。
                        _owner_enforced = bool(repo_key and issue_id and row)
                        if repo_key and issue_id and not row:
                            log.info(f"Event {seq}: ownership guard — event not found, "
                                     f"{status} write is a no-op (expect repo={repo_key} "
                                     f"issue={issue_id})")
                        elif _owner_enforced and _event_owner_mismatch(
                                row[2], row[3], repo_key, issue_id):
                            log.warning(f"Event {seq}: ownership mismatch — actual "
                                        f"repo={row[2] or ''} issue={row[3] or ''}, "
                                        f"expected repo={repo_key} issue={issue_id}; reject "
                                        f"{status} write (Issue #6409)")
                            return
                        # 接管态保护：事件一旦被标记 takeover（接手的是人，不是 worker），
                        # worker 侧的迟到 complete/fail 一律不得改写；只有接管服务自己
                        # （finish/abort，allow_from_takeover=True）能落终态。
                        if row and row[0] == "takeover" and status in ("completed", "failed", "cancelled"):
                            if not allow_from_takeover:
                                log.info(f"Event {seq} is taken over by a human, skip {status} overwrite")
                                return
                            log.info(f"Event {seq}: takeover -> {status} (by takeover service)")
                        if row and row[0] in ("completed", "failed", "cancelled", "superseded") and status in ("completed", "failed", "cancelled"):
                            _revive_ok = (revive_from_timeout_failed
                                          and row[0] == "failed" and status == "completed")
                            # Issue #3834：接管 finish 是用户授权的终态写入。若让渡时 cancel_task
                            # 已把事件级联收敛成 cancelled（cascade 合成补偿），而 mark_task_takeover
                            # 未把状态拉回 takeover（老实例/写入竞态），旧实现会在这里静默跳过 →
                            # 事件仍是补偿文案、无 structured_output，下一节点永远不派发。
                            # 窄口子：仅接管服务（allow_from_takeover=True）且 cancelled→completed/failed 放行。
                            # #3834 复审③：failed 也对称放行——接管失败时事件同样停在让渡期 cancelled，
                            # 不放行会留下「接口返回 failed、库里却还是 cancelled+合成补偿文案」的口径分裂。
                            _takeover_ok = (allow_from_takeover
                                            and row[0] == "cancelled" and status in ("completed", "failed"))
                            if not (_revive_ok or _takeover_ok):
                                log.info(f"Event {seq} already {row[0]}, skip {status} overwrite (result={result[:60]})")
                                # R2 自愈：首写 payload 失败登记过 pending → 重复 complete
                                # 终态短路时补写大字段（清标记；仍不覆盖终态字段）。
                                if _payload_is_pending(seq) and (agent_logs or structured_output is not None):
                                    if _write_event_payload_fields(seq, agent_logs, structured_output):
                                        _payload_clear_pending(seq)
                                        log.info(f"Event {seq}: backfilled pending payload on duplicate complete")
                                return
                            if _takeover_ok:
                                log.info(f"Event {seq}: cancelled -> {status} via takeover finish "
                                         f"(Issue #3834 authorized revive)")
                            else:
                                log.info(f"Event {seq}: failed -> completed via timeout revive "
                                         f"(Issue #1071 narrow gate)")
                        # Issue #3433：显式结构化原因里的 message 优先于 #1503 机器摘要（仅空 result 时）
                        _result_was_empty = not (result or "").strip()
                        _raw_failure_info = parse_failure_info(failure_info)
                        # 放在终态保护之后：被 skip 的覆盖写入不产生兜底。
                        if _is_terminal and not (result or "").strip():
                            _ec = exit_code if exit_code is not None else "?"
                            # Issue #4448：负数 exit_code（信号终止）的兜底摘要保持
                            # #1503 骨架为前缀，追加 kill 来源 / cause（无登记 → 沙箱驱逐
                            # 兜底口径）与执行 agent 语境；非负 exit 保持原骨架不变
                            # （#1503 既有断言回归保护；终态 ⇔ result 非空不变量不受影响）。
                            if isinstance(exit_code, int) and exit_code < 0:
                                from src.domains.runtime.agents.failure_info import (
                                    signal_name_for_exit, infer_term_cause)
                                _sig = signal_name_for_exit(exit_code) or "SIGKILL"
                                _cause = infer_term_cause(exit_code, "")
                                _agent_hint = str(row[1] or "") if row else ""
                                # Issue #6133：infra 中断 result 同时保留 cause 与 duration，
                                # 供 QA verdict 归一化与对账回溯（SIGHUP/sandbox_evict）。
                                _dur_hint = (f", duration={duration}s"
                                             if duration is not None else "")
                                result = (f"{status} (exit_code={_ec}, "
                                          f"killed_by={_sig} (cause={_cause}) "
                                          f"agent={_agent_hint}{_dur_hint})")
                            else:
                                result = f"{status} (exit_code={_ec})"
                            log.info(f"Event {seq}: terminal write with empty result, "
                                     f"backfilled default summary (#1503)")
                        cols = _events_columns(c)
                        # Issue #4471：事件 started_at 校正——旧实现把「派发时刻」写进
                        # started_at，而 duration 按任务真正启动时刻起算，两者不同源，
                        # 排队段被误读为执行耗时（seq 114575：started_at=created_at、
                        # duration=911s、实际排队 3956s）。终态收口时若任务侧有真实
                        # started_at，且事件 started_at 仍为空/等于 created_at（= 从未
                        # 被后续写入更新），则校正为任务启动时刻；已有独立 started_at 的
                        # 历史行不动（新数据生效，不做历史回填）。
                        _started_sql = ""
                        _started_param: tuple = ()
                        if _is_terminal and duration is not None and task_id \
                                and "started_at" in cols:
                            try:
                                _ev_times = c.execute(
                                    "SELECT started_at, created_at FROM events WHERE seq=?",
                                    (seq,)).fetchone()
                                _task_t = c.execute(
                                    "SELECT started_at FROM agent_tasks WHERE id=?",
                                    (task_id,)).fetchone()
                                _task_started_at = (_task_t[0] if _task_t else "") or ""
                                _ev_started = (_ev_times[0] if _ev_times else "") or ""
                                _ev_created = (_ev_times[1] if _ev_times else "") or ""
                                _needs_correction = False
                                if _task_started_at:
                                    # created_at 走 DDL 默认值（MySQL CST 墙钟 / SQLite UTC，
                                    # 均无时区），started_at 走 datetime.now(utc).isoformat()
                                    # （带 +00:00）；原始字符串等值永不成立，故归一后比较：
                                    # 事件 started_at 与 created_at 同一时刻即视为「派发时刻」
                                    # （容差覆盖秒级截断与微秒差），否则视为已独立记录，不动。
                                    _needs_correction = not _ev_started
                                    if not _needs_correction:
                                        try:
                                            from datetime import datetime as _dt_cls
                                            _ev_ep = _dt_cls.fromisoformat(
                                                normalize_event_time(_ev_started)).timestamp()
                                            _created_ep = _dt_cls.fromisoformat(
                                                normalize_event_time(_ev_created)).timestamp()
                                            _needs_correction = abs(_ev_ep - _created_ep) <= 1.0  # noqa: E501  # 复审 F1/B2: 1.0s 容差 <undecided: 需要「events/agent_tasks 时间写入的秒级截断与时钟偏差实测」定值>——过大可能把独立记录误判为派发时刻, 过小漏校正
                                        except (ValueError, TypeError):
                                            _needs_correction = (_ev_started == _ev_created)
                                if _needs_correction:
                                    _started_sql = ", started_at=?"
                                    _started_param = (_task_started_at,)
                            except Exception as _se:  # noqa: BLE001 - 校正失败不阻断终态写
                                log.debug(f"Event {seq}: started_at correction skipped: {_se}")
                        # Issue #2432: the node that failed is the event's own agent_type,
                        # read from the row selected above (arch layout keeps it in `row`).
                        if row:
                            _agent_type = str(row[1] or "")
                            _repo_key = str(row[2] or "")
                            _issue_id = str(row[3] or "")
                            _runtime = str(row[4] or "") if len(row) > 4 else ""
                        # Issue #3433：失败终态结构化原因（成功/取消不写，保持既有归档结构）
                        _failure_sql = ""
                        _failure_param = ()
                        _has_failure_info_col = _events_column_exists(c, "failure_info")
                        if status == "failed":
                            _failure_value = finalize_failure_info(
                                failure_info, result=result, exit_code=exit_code,
                                agent=_agent_type, runtime=_runtime)
                            # coding 失败检查 tasks complete 收尾调用，缺失时归因
                            # MissingTasksComplete 并透出到事件 result。
                            if _agent_type == "coding":
                                _tc_messages = _completion_check_messages(
                                    c, seq, task_id, agent_logs)
                                _failure_value = apply_missing_tasks_complete(
                                    _failure_value, messages=_tc_messages,
                                    exit_code=exit_code, agent_type=_agent_type)
                            if _result_was_empty and _raw_failure_info.get("message"):
                                result = (f"[{_failure_value['error_type']}/"
                                          f"{_failure_value['phase_label']}] "
                                          f"{_failure_value['message']}")[:500]
                            result = _annotate_missing_tasks_complete(
                                result, _failure_value)
                            if _has_failure_info_col:
                                _failure_sql = ", failure_info=?"
                                _failure_param = (failure_info_json(_failure_value),)
                        elif (status == "completed" and isinstance(failure_info, dict)
                              and (failure_info.get("completion_evidence")
                                   or failure_info.get("pending_recheck")
                                   or _is_completion_write_error_category(
                                       failure_info.get("finish_reason")))):
                            if _has_failure_info_col:
                                _failure_sql = ", failure_info=?"
                                _failure_param = (failure_info_json(failure_info),)
                        # Issue #2432：失败终态落库失败节点名（执行失败/超时/重试耗尽统一在终态收口）
                        _set_failed_node = status == "failed" and "failed_node" in cols and _agent_type
                        _failed_sql = "" if not _set_failed_node else ", failed_node=?"
                        _failed_param = () if not _set_failed_node else (_agent_type,)
                        # Issue #6409：归属守卫并入终态 UPDATE 条件 + rowcount 断言。
                        # SELECT 校验与 UPDATE 同在 event_lock(seq) 内，防止归属被并发
                        # 改写后仍覆盖其他任务结果。
                        _owner_sql = ""
                        _owner_param = ()
                        if _owner_enforced:
                            # 用 SELECT 到的实际归属值做条件（已归一校验通过），
                            # 防止并发改写归属后覆盖其他任务结果。
                            _owner_sql = " AND repo_key=? AND issue_id=?"
                            _owner_param = (row[2], row[3])
                        # 终态 UPDATE：锁内短写
                        c.execute(
                            "UPDATE events SET status=?, exit_code=?, duration=?, completed_at=?, "
                            "result=?" + _started_sql + _failed_sql + _failure_sql
                            + " WHERE seq=?" + _owner_sql,
                            (status, exit_code, duration, completed_at, result)
                            + _started_param + _failed_param + _failure_param
                            + (seq,) + _owner_param)
                        _owner_ok = (not _owner_enforced) or c.rowcount > 0
                        if _owner_ok:
                            _sync_dispatch_receipt_cursor(
                                c, seq, status, result=result, failure_info=failure_info)
                        db.commit()
                        if not _owner_ok:
                            log.warning(f"Event {seq}: ownership changed concurrently, "
                                        f"skip {status} write (expect repo={repo_key} "
                                        f"issue={issue_id}, Issue #6409)")
                            return
                        _terminal_written = True
                        # Issue #6675：QA 完成时把「实际已审 head」回写为一等字段，
                        # 供队列 drain 折叠已被覆盖的同 head 派发。取值按执行侧锚点
                        # 观测、结论记录的被审 head、派发锚点的优先序解析。
                        if status == "completed" and _agent_type == "qa":
                            try:
                                c.execute("SELECT payload FROM events WHERE seq=?", (seq,))
                                _prow = c.fetchone()
                                if _prow:
                                    try:
                                        _pv = json.loads(_prow[0] or "{}")
                                    except Exception:
                                        _pv = {}
                                    if not isinstance(_pv, dict):
                                        _pv = {}
                                    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                                        derive_reviewed_head_sha as _derive_reviewed,
                                    )
                                    _reviewed = _derive_reviewed(_pv, result, "")
                                    _prev_reviewed = str(
                                        _pv.get("reviewed_head_sha") or "").strip().lower()
                                    if _reviewed and _prev_reviewed != _reviewed:
                                        _pv["reviewed_head_sha"] = _reviewed
                                        _pv["_reviewed_head_sha"] = _reviewed
                                        c.execute(
                                            "UPDATE events SET payload=? WHERE seq=?",
                                            (json.dumps(_pv, ensure_ascii=False), seq))
                                        db.commit()
                                        log.info(
                                            f"Event {seq}: reviewed_head_sha={_reviewed[:12]} "
                                            f"(qa completion)")
                                    # Issue #6859：标记平台锚点回写，在完成事务外执行。
                                    if _reviewed:
                                        _pr_num = str(_pv.get("pr_number") or "").strip()
                                        _rk = _repo_key or repo_key or str(
                                            _pv.get("repo_key") or "")
                                        if _rk and _pr_num:
                                            _anchor_writeback = (_rk, _pr_num, _reviewed)
                            except Exception:  # noqa: BLE001 - 回写失败不阻断完成，但保留堆栈
                                log.exception(
                                    f"Event {seq}: persist reviewed_head_sha failed")
                        # Issue #3927 审查 R2：agent_logs/structured_output 在 event_lock
                        # 内补写（终态先行、大字段补齐拆事务；MySQL 不持全局锁，
                        # SQLite 由外层 _write_guard 覆盖）。失败登记 pending，
                        # 重复 complete 短路时自愈补写，不再有「completed 而
                        # structured_output 永久为空」的不可自愈路径。
                        _write_payload = "structured_output" in cols
                        try:
                            _payload_ok = _write_event_payload_fields(
                                seq, agent_logs, structured_output if _write_payload else None)
                        except Exception as _pe:  # noqa: BLE001 - payload 失败不回滚终态
                            _payload_ok = False
                            log.warning(f"Event {seq}: write payload fields raised: {_pe}")
                        if _payload_ok:
                            _payload_clear_pending(seq)
                        elif agent_logs or structured_output is not None:
                            _payload_mark_pending(seq)
                    except Exception as e:
                        log.warning(f"Failed to update event complete {seq}: {e}")
                        # Issue #6048 复审 R1：默认吞异常保持既有宽容语义；调用方显式
                        # raise_on_error=True 时向上抛出，供 fail-closed 重试/补偿判定。
                        # 此前无此口子导致 _fail_event 依赖抛错的补偿路径在生产不可达。
                        if raise_on_error:
                            raise
    # Issue #6859：任务收尾把实审 head 回写平台锚点，供跨会话/工作区重建后的复评做
    # 增量 diff。锁外执行、写失败不阻断完成（锚点缺失时复评回退 PR 评论解析）。
    if _anchor_writeback:
        _wrk, _wpr, _wsha = _anchor_writeback
        try:
            from src.domains.runtime.pr_review_anchor import (
                SOURCE_PLATFORM, upsert_anchor as _upsert_anchor)
            _upsert_anchor(_wrk, _wpr, _wsha, anchor_source=SOURCE_PLATFORM,
                           updated_by=f"qa_completion:event:{seq}")
        except Exception:  # noqa: BLE001 - 回写失败不阻断完成
            log.warning(f"Event {seq}: persist pr review anchor failed "
                        f"({_wrk} #{_wpr})")
    # Issue #2432：失败终态（执行失败/超时/重试耗尽）→ 异步通知飞书群，异常不阻断
    if _terminal_written and status == "failed" and _repo_key:
        mark_issue_failed_after_event(_repo_key, _issue_id, seq, _agent_type)
        _notify_pipeline_failure(_repo_key, _issue_id, _agent_type, seq)
    # 完成事件与 mark_issue_failed_after_event 对称：失败节点重跑成功后恢复需求状态。
    if _terminal_written and status == "completed" and _repo_key and _issue_id:
        resume_issue_after_completed_event(_repo_key, _issue_id, seq, _agent_type)
    # 事件进入终态 → 释放活跃守卫（允许同 (issue,agent) 开启新事件）
    if status in ("completed", "failed", "cancelled"):
        _release_guard_by_seq(seq)
        # Issue #1667：前序 A2A 事件终态 → 自动派发排队在其后的 handoff（仅一次）
        _drain_a2a_queue_after_terminal(seq)
    # WAL checkpoint 在 db_lock 释放后执行
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception:
        pass


def resolve_event_type_for_seq(seq, *, context: str = "") -> tuple[str, bool]:
    """按事件序号回查 events.event_type，返回 ``(value, hit)``（Issue #5030 统一入口）。

    存量任务行 `event_type` 为空（直派落库硬编码空串的历史缺陷）时，入队
    （``service.enqueue_task``）、claim 下发（``service._backfill_claim_event_type``）
    与远端 worker（``agent._backfill_task_event_type``）都按 ``event_seq`` 回查权威
    事件类型，保证 ``DEVOPS_EVENT_TYPE`` 契约有来源。返回 ``hit=False`` 覆盖序号缺失、
    解析失败、无 events 行或查询异常——补偿逻辑不得把契约缺失升级为任务失败；
    查询异常只记日志，``context`` 由调用方拼装定位信息。
    """
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return "", False
    if not _seq:
        return "", False
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT event_type FROM events WHERE seq=?", (_seq,))
            row = c.fetchone()
    except Exception as e:  # noqa: BLE001 - 兜底查询失败不阻断调用方
        log.warning(f"{context or 'event_type_for_seq'}: lookup failed seq={_seq}: {e}")
        return "", False
    value = str(row[0] or "") if row else ""
    return value, bool(value)


def event_type_for_seq(seq) -> str:
    """按事件序号回查 events.event_type（写侧落库兼容包装，见
    ``resolve_event_type_for_seq``）。"""
    return resolve_event_type_for_seq(seq)[0]


def get_events(repo_key: str, agent_type: str = "", issue_id: str = "",
               status: str = "", limit: int = 50, offset: int = 0,
               include_payload: bool = False, event_types=(),
               after_seq: int = 0) -> list[dict]:
    """查询事件列表，支持按 agent/issue/status 过滤。

    - `status`：单值或状态集合（集合按 `IN` 过滤）；
    - `event_types`：事件类型集合，非空时按 `IN` 过滤；
    - `after_seq`：只取 seq 严格大于该值的事件（轮次边界收窄）；
    - include_payload=True 时附带解析后的 payload（仅取 files/guard_impact 视图，
      避免大 payload 全量返回；Issue #996 展示需求）。
    """
    clauses = ["repo_key=?"]
    params = [repo_key]

    if agent_type:
        clauses.append("agent_type=?")
        params.append(agent_type)
    if issue_id:
        clauses.append("issue_id=?")
        params.append(issue_id)
    if status:
        statuses = list(status) if isinstance(status, (list, tuple, set)) else [status]
        statuses = [str(s) for s in statuses if str(s).strip()]
        if len(statuses) == 1:
            clauses.append("status=?")
            params.append(statuses[0])
        elif statuses:
            clauses.append("status IN (%s)" % ",".join("?" * len(statuses)))
            params.extend(statuses)
    if event_types:
        types = [event_types] if isinstance(event_types, str) else list(event_types)
        types = [str(t) for t in types if str(t).strip()]
        if types:
            clauses.append("event_type IN (%s)" % ",".join("?" * len(types)))
            params.extend(types)
    if after_seq:
        clauses.append("seq>?")
        params.append(int(after_seq))

    where = " AND ".join(clauses)
    with db_lock:
        c = db.cursor()
        try:
            _payload_col = ", payload" if include_payload else ""
            # Issue #2432：failed_node 为后加列（老库可能尚未迁移），缺失时降级为 NULL。
            _has_failed_node = _events_column_exists(c, "failed_node")
            _failed_col = ", failed_node" if _has_failed_node else ", NULL AS failed_node"
            c.execute(
                f"SELECT seq, issue_id, event_type, agent_type, title, actor, summary, status, created_at, runtime, skill, exit_code, duration, started_at, completed_at{_payload_col}{_failed_col} FROM events WHERE {where} ORDER BY seq DESC LIMIT ? OFFSET ?",
                params + [limit, offset]
            )
            out = []
            for r in c.fetchall():
                item = {
                    "seq": r[0], "issue_id": r[1], "event_type": r[2], "agent_type": r[3] or "",
                    "title": r[4] or r[2], "actor": r[5] or "", "summary": r[6] or r[4] or r[2],
                    "status": r[7], "created_at": normalize_event_time(r[8]),
                    "runtime": r[9] or "", "skill": r[10] or "",
                    "exit_code": r[11], "duration": r[12],
                    "started_at": normalize_event_time(r[13] or ""),
                    "completed_at": normalize_event_time(r[14] or ""),
                    "failed_node": (r[16] or "") if include_payload and len(r) > 16 else (
                        (r[15] or "") if not include_payload and len(r) > 15 else ""),
                }
                if include_payload:
                    item.update(payload_view_from_json(r[15], seq=r[0]))
                out.append(item)
            return out
        except Exception:
            return []


def _events_column_exists(c, col: str) -> bool:
    """events 表是否已有指定列（Issue #2432 后加列兼容老库）。

    Issue #2432 review: PRAGMA is sqlite-only; go through the shared two-backend
    probe so the check also works on MySQL (three-database topology).
    """
    from src.domains.runtime.schema_probe import column_exists
    return column_exists(c, "events", col)


def get_event_count(repo_key: str, status: str = "") -> int:
    """统计事件数量"""
    clauses = ["repo_key=?"]
    params = [repo_key]
    if status:
        clauses.append("status=?")
        params.append(status)
    with db_lock:
        try:
            c = db.cursor()
            c.execute(f"SELECT COUNT(*) FROM events WHERE {' AND '.join(clauses)}", params)
            return c.fetchone()[0]
        except Exception:
            return 0


# ====== Issue #5034：A2A 派发前「最新 QA verdict 与 PR head 对齐」读路径 ======
# 台账 = events 表（a2a_event payload），不新增表/迁移：
#   - latest QA verdict：同 (repo_key, pr_number) 下 agent_type='qa' 的最近一条事件，
#     按 seq 取最新（seq 单调递增，等价评论时间/流水线顺序）；payload.pr_number 兼容
#     字符串与数字两种历史写法。
#   - coding 幂等键 (repo, pr, head_sha, verdict)：命中判据 = 已落库 coding a2a 事件
#     payload 的 `_qa_verdict_seq`（最新 verdict 的事件 seq 唯一标识本轮结论）。
# B2 数值五源（MR !2638 平台第2轮复审）：<undecided: 需要 events 表行数与
# (repo_key, pr_number) 事件查询 p95 实测定界；500 为有界扫描 policy bound，
# 防 db_lock 内长扫。env 可覆盖以便测量后调参>。
import os as _os_mod
_QA_VERDICT_SCAN_LIMIT = int(
    (_os_mod.environ.get("GRAPE_QA_VERDICT_SCAN_LIMIT") or "500").strip() or 500)
_QA_VERDICT_CODING_OK_STATUS = ("pending", "queued", "dispatched", "running",
                                "completed", "takeover")


def _payload_pr_number(payload: dict) -> str:
    """事件 payload 的 PR 号：顶层优先，兼容 PR webhook 的嵌套对象（Issue #5034 R2）。"""
    if not isinstance(payload, dict):
        return ""
    direct = str(payload.get("pr_number") or "").strip().lstrip("#")
    if direct:
        return direct
    for _key in ("pull_request", "merge_request"):
        pr_obj = payload.get(_key)
        if isinstance(pr_obj, dict):
            for _f in ("number", "iid"):
                _v = str(pr_obj.get(_f) or "").strip().lstrip("#")
                if _v:
                    return _v
    obj_attrs = payload.get("object_attributes")
    if isinstance(obj_attrs, dict):
        for _f in ("iid", "number"):
            _v = str(obj_attrs.get(_f) or "").strip().lstrip("#")
            if _v:
                return _v
    return ""


def _normalize_issue_number(value) -> str:
    """Issue 号归一唯一实现：复用 kernel 单源，容忍 ``#`` 前缀与空白。"""
    return normalize_issue_ident(value)


def _payload_issue_number(payload: dict) -> str:
    """事件 payload 的 issue 号：``issue_number`` 优先，兼容 ``issue_id``（Issue #6749）。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("issue_number", "issue_id"):
        val = _normalize_issue_number(payload.get(key))
        if val:
            return val
    return ""


def _load_event_payload(raw) -> dict:
    try:
        parsed = json.loads(raw or "{}")
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def find_latest_qa_event_by_pr(repo_key: str, pr_number, round_number: int = 0,
                               issue_number=None, head_sha: str = "",
                               limit: int = _QA_VERDICT_SCAN_LIMIT) -> dict:
    """同 (repo, PR[, issue]) 最新一条 qa a2a 事件（按 seq 倒序），无记录/异常返回 {}。

    返回 ``{seq, status, result, summary, payload, structured, idempotency_key,
    round, created_at, completed_at, exit_code, duration, failure_info,
    mustfix_unresolved, mustfix_summary}``。
    只取 qa 的 a2a_event：QA verdict 由 qa Agent 任务产出；PR 侧原始 review webhook
    （pull_request_review/note_hook_pr）不是 QA 结论，不纳入判定。

    Issue #6133：补取 exit_code/duration/failure_info，供 verdict 归一化区分 infra
    终止（沙箱驱逐 SIGHUP / cause=sandbox_evict / exit_code=-1）与真实审查失败。

    Issue #5202：``round_number`` 非 0 时只取该轮次事件，供派发门禁判断「同 head
    同轮已有结论」而不同轮次（r5→r6）合法放行。形参名避开内置 ``round``。

    Issue #6749：``pr_number`` 按数值归一，缺失/``"0"``/``0`` 表示 issue 级流程，
    直接返回 {}；传 ``issue_number`` 时只匹配同单事件（payload 缺 issue 维度时
    不收紧），避免"PR 0"把同仓所有 issue 级 QA 事件合成一个跨单合集。

    Issue #6939：``head_sha`` 非空时只取实际被审 head 与之对齐的当轮结论；
    返回的 ``mustfix_unresolved`` / ``mustfix_summary`` 复用 qa_gate 单一计数口径，
    供派发门禁按 PR+head 读取必修状态。
    """
    _pr = _normalize_pr_number(pr_number)
    _issue = _normalize_issue_number(issue_number)
    _head = str(head_sha or "").strip().lower()
    if not (repo_key and _pr):
        return {}
    try:
        _want_round = int(round_number or 0)
    except (TypeError, ValueError):
        _want_round = 0
    try:
        with db_lock:
            c = db.cursor()
            _has_structured = _events_column_exists(c, "structured_output")
            _sel_struct = "structured_output" if _has_structured else "NULL AS structured_output"
            # QA 复审：structured_output/failure_info 有列存在性保护，exit_code/
            # duration 也按同一口径保护，避免老库缺列整条查询失败。
            _has_exit = _events_column_exists(c, "exit_code")
            _sel_exit = "exit_code" if _has_exit else "NULL AS exit_code"
            _has_duration = _events_column_exists(c, "duration")
            _sel_duration = "duration" if _has_duration else "NULL AS duration"
            _has_failure = _events_column_exists(c, "failure_info")
            _sel_failure = "failure_info" if _has_failure else "NULL AS failure_info"
            c.execute(
                "SELECT seq, status, result, summary, payload, created_at, completed_at, "
f"{_sel_struct}, {_sel_exit}, {_sel_duration}, {_sel_failure}, "
                f"idempotency_key FROM events "
                "WHERE repo_key=? AND agent_type='qa' "
                "AND event_type='a2a_event' ORDER BY seq DESC LIMIT ?",
                (repo_key, max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))))
        # Issue #5034: fetchall moved out of db_lock (execute completed under lock;
        # fetching buffered rows outside the lock removes the A7 bulk-scan shape).
        rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_latest_qa_event_by_pr failed ({repo_key}/#{_pr}): {e}")
        return {}
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        derive_reviewed_head_sha, event_round,
    )
    from src.kernel.sha_snapshot import same_commit
    from src.domains.runtime.qa_gate import (
        count_unresolved_required, summarize_unresolved_required,
    )
    for row in rows:
        payload = _load_event_payload(row[4])
        if _payload_pr_number(payload) != _pr:
            continue
        if (_issue and _payload_issue_number(payload) not in ("", _issue)):
            continue
        _idem_key = str(row[11] or "").strip() if len(row) > 11 else ""
        # Issue #5202：轮次读侧复用 event_round 单一实现，补读 DB 列幂等键与
        # context/result/summary，避免 payload 缺字段时轮次过滤漏掉历史事件。
        _evt_round = event_round(
            payload, _idem_key, row[2] or "", row[3] or "")
        if _want_round and _evt_round != _want_round:
            continue
        structured = None
        if len(row) > 7 and row[7]:
            try:
                parsed = json.loads(row[7])
                structured = parsed if isinstance(parsed, dict) else None
            except Exception:
                structured = None
        if _head:
            _reviewed_head = derive_reviewed_head_sha(
                payload, row[2] or "", row[3] or "")
            if _reviewed_head and not same_commit(_reviewed_head, _head):
                continue
        _blob = row[2] or ""
        if isinstance(structured, dict):
            _concl = str(structured.get("conclusion") or "").strip()
            if _concl:
                _blob = _concl
        _mustfix = count_unresolved_required(_blob)
        return {"seq": int(row[0] or 0), "status": str(row[1] or ""),
                "result": row[2] or "", "summary": row[3] or "",
                "payload": payload, "structured": structured,
                "idempotency_key": _idem_key, "round": _evt_round,
                "created_at": row[5] or "", "completed_at": row[6] or "",
                "exit_code": row[8],
                "duration": row[9],
                "failure_info": parse_failure_info(row[10]),
                "mustfix_unresolved": _mustfix,
                "mustfix_summary": (summarize_unresolved_required(_blob)
                                    if _mustfix else "")}
    return {}


def find_qa_events_after_seq_by_pr(repo_key: str, pr_number, after_seq: int,
                                   limit: int = _QA_VERDICT_SCAN_LIMIT) -> list:
    """同 (repo, PR) 下 seq 晚于 ``after_seq`` 的 qa a2a 事件（按 seq 倒序）。

    Issue #6909：守卫需要判定「旧 pass 之后是否已产生覆盖它的新结论」。
    ``find_latest_qa_event_by_pr`` 按 issue 维度过滤并只返回最新一条，新一轮结论
    挂在其它 issue 维度时会被漏掉；这里只按 PR 维度取增量，issue/head/verdict
    判定交给调用方。返回结构与 ``find_latest_qa_event_by_pr`` 一致；读失败返回
    空列表，调用方保持原判定（不静默放行）。

    PR 号在 payload JSON 内，SQL 先按 ``payload LIKE %pr%`` 收窄再取
    ``_QA_VERDICT_SCAN_LIMIT`` 行，避免高活跃仓库在全仓 qa 事件上先 LIMIT 后
    过滤而漏掉目标 PR 的新结论（与 ``find_completed_qa_events_by_pr`` 同口径）；
    Python 侧仍按 PR 号精确复核，LIKE 只做收窄不做最终判定。
    """
    _pr = str(pr_number or "").strip().lstrip("#")
    try:
        _after = int(after_seq or 0)
    except (TypeError, ValueError):
        _after = 0
    if not (repo_key and _pr) or _after <= 0:
        return []
    try:
        with db_lock:
            c = db.cursor()
            _has_structured = _events_column_exists(c, "structured_output")
            _sel_struct = "structured_output" if _has_structured else "NULL AS structured_output"
            _has_exit = _events_column_exists(c, "exit_code")
            _sel_exit = "exit_code" if _has_exit else "NULL AS exit_code"
            _has_duration = _events_column_exists(c, "duration")
            _sel_duration = "duration" if _has_duration else "NULL AS duration"
            _has_failure = _events_column_exists(c, "failure_info")
            _sel_failure = "failure_info" if _has_failure else "NULL AS failure_info"
            c.execute(
                "SELECT seq, status, result, summary, payload, created_at, completed_at, "
                f"{_sel_struct}, {_sel_exit}, {_sel_duration}, {_sel_failure}, "
                "idempotency_key FROM events "
                "WHERE repo_key=? AND agent_type='qa' AND event_type='a2a_event' "
                "AND seq>? AND payload LIKE ? ORDER BY seq DESC LIMIT ?",
                (repo_key, _after, f"%{_pr}%",
                 max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))))
        # execute 在锁内完成，fetchall 移出 db_lock（与 #5034 同口径）。
        rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_qa_events_after_seq_by_pr failed ({repo_key}/#{_pr}): {e}")
        return []
    out = []
    for row in rows:
        payload = _load_event_payload(row[4])
        if _payload_pr_number(payload) != _pr:
            continue
        structured = None
        if len(row) > 7 and row[7]:
            try:
                parsed = json.loads(row[7])
                structured = parsed if isinstance(parsed, dict) else None
            except Exception:
                structured = None
        out.append({"seq": int(row[0] or 0), "status": str(row[1] or ""),
                    "result": row[2] or "", "summary": row[3] or "",
                    "payload": payload, "structured": structured,
                    "idempotency_key": str(row[11] or "").strip() if len(row) > 11 else "",
                    "created_at": row[5] or "", "completed_at": row[6] or "",
                    "exit_code": row[8],
                    "duration": row[9],
                    "failure_info": parse_failure_info(row[10])})
    return out


def find_completed_qa_events_by_pr(repo_key: str, pr_number,
                                   exclude_seq: int = 0,
                                   limit: int = _QA_VERDICT_SCAN_LIMIT) -> list:
    """同 (repo, PR) 下已完成的 qa a2a 事件（按 seq 倒序，Issue #6675）。

    供队列 drain 按「实际已审 head」去重：只把 ``completed`` 计入覆盖，
    failed/cancelled 允许重试。返回 ``[{seq, payload, result, summary,
    completed_at}]``；读失败返回空列表（调用方 fail-open 放行）。

    PR 号在 payload JSON 内，SQL 先按 ``payload LIKE %pr%`` 收窄再取
    ``_QA_VERDICT_SCAN_LIMIT`` 行，避免高活跃仓库在全仓 qa 完成事件上先
    LIMIT 后过滤而漏掉目标 PR；嵌套 PR 对象同样含该数字子串，不会漏取。
    """
    _pr = str(pr_number or "").strip().lstrip("#")
    if not (repo_key and _pr):
        return []
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, payload, result, summary, completed_at, "
                "idempotency_key FROM events "
                "WHERE repo_key=? AND agent_type='qa' AND event_type='a2a_event' "
                "AND status='completed' AND payload LIKE ? ORDER BY seq DESC LIMIT ?",
                (repo_key, f"%{_pr}%",
                 max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))))
        # Issue #5034 同款：execute 在锁内完成，fetchall 移出 db_lock。
        rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_completed_qa_events_by_pr failed ({repo_key}/#{_pr}): {e}")
        return []
    out = []
    for row in rows:
        seq = int(row[0] or 0)
        if _exclude and seq == _exclude:
            continue
        payload = _load_event_payload(row[1])
        if _payload_pr_number(payload) != _pr:
            continue
        out.append({"seq": seq, "payload": payload, "result": row[2] or "",
                    "summary": row[3] or "", "completed_at": row[4] or "",
                    "idempotency_key": str(row[5] or "")})
    return out


def find_coding_dispatch_for_qa_verdict(repo_key: str, pr_number, verdict_seq: int,
                                        head_sha: str = "",
                                        limit: int = _QA_VERDICT_SCAN_LIMIT) -> dict:
    """幂等键 (repo, pr, head_sha, verdict) 是否已有 coding 派发事件。

    以 ``payload._qa_verdict_seq`` 精确对齐本轮 verdict（seq 唯一），head sha 仅作
    辅助校验（前缀对齐，兼容 7 位短 sha）。failed/cancelled/timeout 视为可重试，
    不计入命中（与 #1770 失败重试口径一致）。
    """
    _pr = str(pr_number or "").strip().lstrip("#")
    try:
        _vseq = int(verdict_seq or 0)
    except (TypeError, ValueError):
        _vseq = 0
    if not (repo_key and _pr and _vseq):
        return {}
    _head = str(head_sha or "").strip().lower()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, status, created_at, payload FROM events WHERE repo_key=? "
                "AND agent_type='coding' AND event_type='a2a_event' "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))))
        # Issue #5034: fetchall moved out of db_lock (execute completed under lock;
        # fetching buffered rows outside the lock removes the A7 bulk-scan shape).
        rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_coding_dispatch_for_qa_verdict failed ({repo_key}/#{_pr}): {e}")
        return {}
    for row in rows:
        status = str(row[1] or "").strip()
        if status not in _QA_VERDICT_CODING_OK_STATUS:
            continue
        payload = _load_event_payload(row[3])
        if _payload_pr_number(payload) != _pr:
            continue
        try:
            _row_vseq = int(payload.get("_qa_verdict_seq") or 0)
        except (TypeError, ValueError):
            _row_vseq = 0
        if _row_vseq != _vseq:
            continue
        _row_head = str(payload.get("_qa_verdict_head_sha") or "").strip().lower()
        if _head and _row_head and not (_head.startswith(_row_head) or _row_head.startswith(_head)):
            continue
        return {"seq": int(row[0] or 0), "status": status,
                "created_at": row[2] or ""}
    return {}


def find_coding_dispatch_for_baseline_evidence(
        repo_key: str, pr_number, head_sha: str, base_sha: str = "",
        mergeable: bool | None = None, conflict_passed: bool | None = None,
        limit: int = _QA_VERDICT_SCAN_LIMIT) -> dict:
    """Issue #7686：基线证据去重——查找已派发的 coding 事件中具有相同 head+base 证据的记录。

    与 ``find_coding_dispatch_for_qa_verdict`` 共用同一 events 表扫描路径，
    但匹配键为 (repo, pr, head_sha, base_sha, mergeable, conflict_passed) 而非 verdict seq。
    """
    _pr = str(pr_number or "").strip().lstrip("#")
    if not (repo_key and _pr and head_sha):
        return {}
    _head = str(head_sha or "").strip().lower()
    _base = str(base_sha or "").strip().lower()
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, status, created_at, payload FROM events WHERE repo_key=? "
                "AND agent_type='coding' AND event_type='a2a_event' "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))))
        rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_coding_dispatch_for_baseline_evidence failed ({repo_key}/#{_pr}): {e}")
        return {}
    for row in rows:
        status = str(row[1] or "").strip()
        if status not in _QA_VERDICT_CODING_OK_STATUS:
            continue
        payload = _load_event_payload(row[3])
        if _payload_pr_number(payload) != _pr:
            continue
        _row_head = str(payload.get("_qa_dispatch_baseline_head_sha")
                         or payload.get("_qa_verdict_head_sha")
                         or payload.get("head_sha") or "").strip().lower()
        if _head and _row_head and not (_head.startswith(_row_head) or _row_head.startswith(_head)):
            continue
        _row_base = str(payload.get("_qa_dispatch_baseline_base_sha")
                         or payload.get("_qa_verdict_base_sha")
                         or payload.get("base_sha") or "").strip().lower()
        if _base and _row_base and _row_base != _base:
            continue
        _row_mergeable = payload.get("_qa_dispatch_baseline_mergeable")
        if mergeable is not None and _row_mergeable is not None and bool(_row_mergeable) != bool(mergeable):
            continue
        _row_conflict = payload.get("_qa_dispatch_baseline_conflict_passed")
        if conflict_passed is not None and _row_conflict is not None and bool(_row_conflict) != bool(conflict_passed):
            continue
        return {"seq": int(row[0] or 0), "status": status,
                "created_at": row[2] or ""}
    return {}


# ====== Issue #5132：QA 复审派发前的「同 head 去重 / 下游 coding 运行中」读路径 ======
# 与 #5034 共用同一台账（events 表 a2a_event payload），不新增表/迁移。
_CODING_ACTIVE_STATUS = ("pending", "queued", "dispatched", "running")


def find_active_coding_event_by_pr(repo_key: str, pr_number,
                                   issue_number=None,
                                   exclude_seq: int = 0,
                                   limit: int = _QA_VERDICT_SCAN_LIMIT) -> dict:
    """同 (repo, PR) 下仍在运行的 coding a2a 事件，无命中返回 {}。

    供 Issue #5132 的 QA 复审前置门禁判定「下游 coding running/queued」。
    ``existing`` 返回 ``{seq, status, created_at, payload, blocking_seqs}``；
    失败/取消/超时等终态不计入（允许在其结束后正常复审）。

    Issue #5379：返回值额外带 ``blocking_seqs``（全部命中的活跃 coding seq，升序，
    首项即最短等待约束）。QA 复审延迟/排队需要按**全部**活跃事件定位阻塞，避免只
    等最新一条就提前补派。``exclude_seq`` 为发起方自身事件 seq（source=self），精确
    排除后自身事件不再被误判成「下游 active」。
    """
    _pr = str(pr_number or "").strip().lstrip("#")
    _issue = _normalize_issue_number(issue_number)
    if not (repo_key and _pr):
        return {}
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, status, created_at, payload FROM events WHERE repo_key=? "
                "AND agent_type='coding' AND event_type='a2a_event' "
                "ORDER BY seq DESC LIMIT ?",
                (repo_key, max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))))
        # Issue #5034 同款：execute 在锁内完成，fetchall 移出 db_lock。
        rows = c.fetchall() or []
    except Exception as e:
        log.warning(f"find_active_coding_event_by_pr failed ({repo_key}/#{_pr}): {e}")
        return {}
    _matches = []
    for row in rows:
        if _exclude and int(row[0] or 0) == _exclude:
            continue
        status = str(row[1] or "").strip()
        if status not in _CODING_ACTIVE_STATUS:
            continue
        payload = _load_event_payload(row[3])
        if _payload_pr_number(payload) != _pr:
            continue
        if _issue and _payload_issue_number(payload) not in ("", _issue):
            continue
        _matches.append({"seq": int(row[0] or 0), "status": status,
                         "created_at": row[2] or "", "payload": payload})
    if not _matches:
        return {}
    _primary = _matches[0]
    _primary["blocking_seqs"] = sorted({int(m["seq"]) for m in _matches})
    return _primary


def _entity_type_where(entity_type: str, params: list) -> str:
    """实体维度 WHERE 片段（Issue #3375），空串 = 不过滤（既有行为）。

    历史行 entity_type 为空（列 DEFAULT ''）时按 event_type 反推实体：
    PR/MR 事件视为 pull_request，其余视为 issue——避免历史 PR 评审行被
    `entity_type=issue` 过滤放行、混入 Issue prompt 摘要。
    """
    if not entity_type:
        return ""
    if entity_type in ("issue", "pull_request"):
        from src.domains.runtime.vcs.event_types import ALL_PR_EVENTS
        _pr_types = sorted(ALL_PR_EVENTS)
        _ph = ",".join("?" for _ in _pr_types)
        params.extend(_pr_types)
        if entity_type == "issue":
            return (" AND (entity_type='issue' OR (COALESCE(entity_type,'')=''"
                    f" AND event_type NOT IN ({_ph})))")
        return (" AND (entity_type='pull_request' OR (COALESCE(entity_type,'')=''"
                f" AND event_type IN ({_ph})))")
    params.append(entity_type)
    return " AND entity_type=?"


def get_events_grouped_by_issue(repo_key: str, entity_type: str = "") -> dict[str, list[dict]]:
    """按 issue_id 聚类事件，返回 {issue_id: [events]}。

    entity_type（Issue #3375）：可选实体维度过滤——
      - ""（默认）：不过滤，兼容既有调用方（行为不变）；
      - "issue"：只取 issue 实体事件（历史空 entity_type 行按 event_type 反推，
        PR/MR 事件不算 issue）；
      - "pull_request"：只取 pull_request 实体事件（含历史空 entity_type 的 PR 行）。
    用于 PR 类事件的上下文注入隔离，避免其他 PR 的评审结论混入。
    """
    _where = "repo_key=? AND issue_id != ''"
    _params: list = [repo_key]
    _where += _entity_type_where(entity_type, _params)
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                f"SELECT seq, issue_id, event_type, agent_type, title, actor, summary, status, created_at FROM events WHERE {_where} ORDER BY seq ASC",
                _params
            )
            rows = c.fetchall()
        except Exception:
            return {}

    grouped = {}
    for r in rows:
        iid = r[1]
        if iid not in grouped:
            grouped[iid] = []
        grouped[iid].append({
            "seq": r[0], "event_type": r[2], "agent_type": r[3] or "",
            "title": r[4] or r[2], "actor": r[5] or "", "summary": r[6] or r[4] or r[2],
            "status": r[7], "created_at": normalize_event_time(r[8]),
        })
    return grouped


def _is_org_scoped_repo(repo_key: str) -> bool:
    """仅团队组织关联仓库启用富任务记忆；普通/个人仓库保持原有摘要逻辑。"""
    try:
        from src.domains.mgmt import public as _mgmt_public

        org_id = _mgmt_public.get_repo_org_id(repo_key)
        return bool(org_id) and not _mgmt_public.get_org_is_personal(str(org_id))
    except Exception as exc:
        # G-2：端口异常不能静默降级成「非组织仓库」，否则结构化任务记忆在单库
        # 拓扑下会永久失效且不可观测。端口已在 mgmt public 内支持单库回退；这里
        # 仅保留 fail-open 兜底并显式留痕（异常=配置/拓扑问题，需告警排查）。
        log.warning(f"org-scoped repo check failed repo={repo_key}: {exc}")
        return False


def get_issue_summary(repo_key: str, max_issues: int = 10, exclude_issue: str = "",
                      entity_type: str = "") -> str:
    """按 Issue 聚类生成事件摘要文本，用于 Prompt 注入。

    组织级仓库（managed_repos.org_id 非空）使用结构化任务记忆；
    普通仓库保持既有 events.result 摘要逻辑，不受组织上下文改动影响。

    exclude_issue：排除当前 Issue（issue-219 方向 A——当前 Issue 不应出现在自己的 pipeline 摘要中）。
    比较时两侧均忽略 '#' 前缀，兼容 events.issue_id 存 "#5" 或 "5" 两种格式。

    entity_type（Issue #3375）：实体维度过滤，透传 get_events_grouped_by_issue/
    _get_latest_result。默认空串 = 既有行为不变（Issue 事件调用无需改动）。
    """
    if _is_org_scoped_repo(repo_key):
        return _get_org_issue_summary(repo_key, max_issues, exclude_issue,
                                      entity_type=entity_type)
    return _get_legacy_issue_summary(repo_key, max_issues, exclude_issue,
                                     entity_type=entity_type)


def _get_legacy_issue_summary(repo_key: str, max_issues: int = 10,
                              exclude_issue: str = "", entity_type: str = "") -> str:
    """原有仓库级摘要：事件流 + events.result 最新摘要（保持原行为）。"""
    grouped = get_events_grouped_by_issue(repo_key, entity_type=entity_type)
    if not grouped:
        return ""

    _ex = str(exclude_issue or "").lstrip("#")
    lines = []
    sorted_issues = sorted(grouped.keys(), key=lambda iid: grouped[iid][-1]["created_at"], reverse=True)[:max_issues]
    if _ex:
        sorted_issues = [iid for iid in sorted_issues if str(iid).lstrip("#") != _ex]

    for iid in sorted_issues:
        events = grouped[iid]
        agent_flow = []
        for ev in events:
            agent = ev["agent_type"] or "?"
            action = ev["event_type"]
            status_icon = {"completed": "✓", "running": "▶", "failed": "✗", "pending": "○"}.get(ev["status"], "?")
            agent_flow.append(f"{agent}:{action}{status_icon}")

        title = events[0]["title"] or iid
        lines.append(f"  {iid} {title} — {' → '.join(agent_flow)}")

        # 注入最新已完成事件的 result 摘要（关键结论，如"部署完成 EIP=xxx"）
        last_result = _get_latest_result(repo_key, iid, entity_type=entity_type)
        if last_result:
            snippet = last_result[:300].replace("\n", " ").strip()
            if len(last_result) > 300:
                snippet += "…"
            lines.append(f"    最新结论: {snippet}")

    return "Issue Pipeline:\n" + "\n".join(lines)


def _get_org_issue_summary(repo_key: str, max_issues: int = 10, exclude_issue: str = "",
                           entity_type: str = "") -> str:
    """组织级：按 Issue 聚类，优先消费结构化任务记忆（仅组织关联仓库调用）。

    每条 Issue 包含：事件流（agent:type✓）+ 最新已完成事件的 result 摘要（截断 300 字符），
    使 Chat Agent 能感知「部署已完成 / PR 已合并」等关键结论，避免重复追问用户已提供的信息。

    exclude_issue：排除当前 Issue（issue-219 方向 A——当前 Issue 不应出现在自己的 pipeline 摘要中）。
    比较时两侧均忽略 '#' 前缀，兼容 events.issue_id 存 "#5" 或 "5" 两种格式。

    entity_type（Issue #3375）：实体维度过滤，透传 get_events_grouped_by_issue/
    _get_latest_result。默认空串 = 既有行为不变（Issue 事件调用无需改动）。
    """
    grouped = get_events_grouped_by_issue(repo_key, entity_type=entity_type)
    if not grouped:
        return ""

    _ex = str(exclude_issue or "").lstrip("#")
    lines = []
    sorted_issues = sorted(grouped.keys(), key=lambda iid: grouped[iid][-1]["created_at"], reverse=True)[:max_issues]
    if _ex:
        sorted_issues = [iid for iid in sorted_issues if str(iid).lstrip("#") != _ex]

    for iid in sorted_issues:
        events = grouped[iid]
        agent_flow = []
        for ev in events:
            agent = ev["agent_type"] or "?"
            action = ev["event_type"]
            status_icon = {"completed": "✓", "running": "▶", "failed": "✗", "pending": "○"}.get(ev["status"], "?")
            agent_flow.append(f"{agent}:{action}{status_icon}")

        title = events[0]["title"] or iid
        lines.append(f"  {iid} {title} — {' → '.join(agent_flow)}")

        # 优先消费 agent_tasks.result_text 的结构化结论（actions/conclusion/
        # artifacts）；events.result 在流结束兜底时可能只是「任务已完成」占位，
        # 不能代表任务真正产出了什么。缺失时再回退旧 result 摘要。
        memories = get_issue_task_digests(repo_key, iid, limit=3)
        digests = [
            build_digest(
                m["output"], agent_type=m.get("agent_type", ""),
                status=m.get("status", ""), task_id=m.get("task_id", ""),
                errors=m.get("errors", ""))
            for m in memories if m.get("output")
        ]
        if digests:
            compact = render_compact(digests[0])
            if compact:
                lines.append(f"    最新结论: {compact}")
            # 不同角色回答不同问题：最新一条作为「最新结论」，其余角色按标签
            # 补充实现/审查/部署结论，避免最新是 coding 时丢掉更早的 QA 结论。
            seen_compact = {compact}
            for role, label in (("coding", "实现"), ("qa", "审查"), ("sre", "部署")):
                item = next(
                    (d for d in digests if d.get("agent_type") == role), None)
                role_compact = render_compact(item) if item else ""
                if role_compact and role_compact not in seen_compact:
                    lines.append(f"    {label}: {role_compact}")
                    seen_compact.add(role_compact)
            verification: list[str] = []
            artifacts: list[str] = []
            for digest in digests:
                verification.extend(digest.get("verification") or [])
                artifacts.extend(digest.get("artifacts") or [])
            if verification:
                lines.append(f"    验证: {'；'.join(verification)[:240]}")
            if artifacts:
                lines.append(f"    产物: {'；'.join(artifacts)[:240]}")
            if not compact and not verification and not artifacts:
                last_result = _get_latest_result(repo_key, iid, entity_type=entity_type)
                if last_result:
                    lines.append(f"    最新结论: {last_result[:300].strip()}…")
        else:
            last_result = _get_latest_result(repo_key, iid, entity_type=entity_type)
            if last_result:
                snippet = last_result[:300].replace("\n", " ").strip()
                if len(last_result) > 300:
                    snippet += "…"
                lines.append(f"    最新结论: {snippet}")

    return "Issue Pipeline:\n" + "\n".join(lines)


_TASK_DIGEST_COLS = ("id, agent_type, status, skill, result_text, errors, "
                     "created_at, completed_at")
# Issue #4412（QA 第三轮）：任务终态词汇单源 = kernel.task_states（含 blocked），
# 此处不再保留本地字面量副本。
_TERMINAL_TASK_STATUSES = TERMINAL_TASK_STATUSES

# 任务记忆选择：不能只按「最新」取——PR 打开/标签回声/无变更复核等后续任务
# 会把真正的实现卡片挤掉。这里按信息量打分，优先保留实现/修复/带产物的任务。
_TASK_NOOP_RE = re.compile(
    r"(?i)(本次无新增|无新增改动|无需新改动|无待处理动作|无新变更|"
    r"仅核对|自身回声|未重复|不重复|无需重复|已交付成果|确认无需|"
    r"任务已完成：级联收敛)")
_TASK_IMPL_RE = re.compile(
    r"(?i)(新增|实现|重构|修复|改造|补充测试|补齐|提交|推送|"
    r"创建 PR|PR\s*#|分支 feat|迁移|升级|删除|替换|落地)")
_TASK_ARTIFACT_RE = re.compile(
    r"(?i)(PR\s*#|merge_requests?/|pull/|分支|commit|提交|comment id|"
    r"评论 id|审核点|review)")


def _task_memory_score(memory: dict) -> float:
    """任务记忆信息量评分：实现/修复/验证/产物加分，无变更回声降权。"""
    output = memory.get("output") or {}
    if not isinstance(output, dict):
        output = {"conclusion": str(output or "")}
    text = " ".join([
        str(output.get("conclusion") or ""),
        str(output.get("issue_summary") or ""),
        " ".join(str(x) for x in output.get("actions") or []),
        " ".join(str(x) for x in output.get("artifacts") or []),
    ])
    actions = output.get("actions") or []
    artifacts = " ".join(str(x) for x in output.get("artifacts") or [])
    score = 0.0
    if _TASK_NOOP_RE.search(text):
        score -= 6.0
    if _TASK_IMPL_RE.search(text):
        score += 3.0
    if _TASK_ARTIFACT_RE.search(artifacts):
        score += 2.0
    if re.search(r"(?i)(pytest|测试|passed|复跑|验证|pre-pr-check)", text):
        score += 1.0
    score += min(len(actions), 6) * 0.2
    return score


def _issue_id_variants(issue_id: str) -> list[str]:
    base = str(issue_id or "").strip()
    if not base:
        return []
    num = base.lstrip("#")
    out: list[str] = []
    for value in (base, num, f"#{num}"):
        if value and value not in out:
            out.append(value)
    return out


def _task_row_to_memory(row) -> dict:
    raw = row[4] or ""
    output = parse_agent_output_json(raw)
    if output is None:
        text = raw.strip()
        output = {"conclusion": text} if text else None
    return {
        "task_id": row[0] or "",
        "agent_type": row[1] or "",
        "status": row[2] or "",
        "skill": row[3] or "",
        "output": output,
        "raw": raw,
        "errors": row[5] or "",
        "created_at": row[6] or "",
        "completed_at": row[7] or "",
    }


def get_issue_task_digests(repo_key: str, issue_id: str = "",
                           agent_types: tuple[str, ...] = (
                               "coding", "qa", "sre", "issue", "vod"),
                           limit: int = 3) -> list[dict]:
    """按角色取该 Issue 最新的终态任务摘要（每角色 1 条，按完成时间倒序）。

    一个 Issue 往往经历 coding → qa → sre：不同角色的结论分别回答「改了什么」
    「验证了什么」「部署了什么」。只取最新一条会丢掉实现细节，因此按角色保留。
    """
    variants = _issue_id_variants(issue_id)
    if not repo_key or not variants:
        return []
    wanted = {str(x) for x in agent_types}
    marks = ",".join("?" * len(variants))
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                f"SELECT {_TASK_DIGEST_COLS} FROM agent_tasks WHERE repo_key=? "
                f"AND issue_id IN ({marks}) AND status IN "
                f"({','.join('?' * len(_TERMINAL_TASK_STATUSES))}) "
                "ORDER BY COALESCE(completed_at, created_at) DESC LIMIT 100",
                (repo_key, *variants, *_TERMINAL_TASK_STATUSES),
            )
            rows = c.fetchall()
        except Exception as exc:
            log.warning(f"read task digests failed repo={repo_key} "
                        f"issue={issue_id}: {exc}")
            return []
    by_role: dict[str, list[dict]] = {}
    for row in rows:
        agent_type = row[1] or ""
        if agent_type not in wanted:
            continue
        by_role.setdefault(agent_type, []).append(_task_row_to_memory(row))
    selected: list[dict] = []
    for agent_type, memories in by_role.items():
        # 同角色取信息量最高的一条；无变更/回声任务只在前者不存在时保留。
        best = max(
            memories,
            key=lambda m: (_task_memory_score(m),
                           str(m.get("completed_at") or "")),
        )
        selected.append(best)
    selected.sort(key=lambda m: str(m.get("completed_at") or ""), reverse=True)
    return selected[:max(1, int(limit or 1))]


def get_latest_task_digest(repo_key: str, issue_id: str = "",
                           task_id: str = "") -> dict:
    """读取任务的结构化产出摘要（优先指定 task_id，否则取该 Issue 最新终态任务）。

    返回 ``{}`` 表示没有可用任务；否则含 task 元信息与解析后的 ``output``。
    结构化字段由 agent 通过 ``grape tasks complete --json`` 写入 result_text。
    """
    if not repo_key:
        return {}
    variants = _issue_id_variants(issue_id)
    with db_lock:
        c = db.cursor()
        try:
            row = None
            if task_id:
                c.execute(
                    f"SELECT {_TASK_DIGEST_COLS} FROM agent_tasks "
                    "WHERE id=? AND repo_key=? LIMIT 1",
                    (str(task_id), repo_key),
                )
                row = c.fetchone()
            if row is None and variants:
                # target.child_task_id 可能是历史 issue/seq 值而非 agent_tasks.id；
                # 指定 id 查不到时回退到该 Issue 的最新终态任务，避免丢执行记忆。
                marks = ",".join("?" * len(variants))
                c.execute(
                    f"SELECT {_TASK_DIGEST_COLS} FROM agent_tasks WHERE repo_key=? "
                    f"AND issue_id IN ({marks}) AND status IN "
                    f"({','.join('?' * len(_TERMINAL_TASK_STATUSES))}) "
                    "ORDER BY COALESCE(completed_at, created_at) DESC LIMIT 1",
                    (repo_key, *variants, *_TERMINAL_TASK_STATUSES),
                )
                row = c.fetchone()
        except Exception as exc:
            log.warning(f"read latest task digest failed repo={repo_key} "
                        f"issue={issue_id}: {exc}")
            return {}
    return _task_row_to_memory(row) if row else {}


def _get_latest_result(repo_key: str, issue_id: str, entity_type: str = "") -> str:
    """获取某 Issue 下最新已完成事件的 result 字段（截断 500 字符）。

    entity_type（Issue #3375）：与 get_events_grouped_by_issue 同口径过滤
    （历史空 entity_type 行按 event_type 反推实体）。
    """
    _where = "repo_key=? AND issue_id=? AND status='completed' AND result IS NOT NULL AND result != ''"
    _params: list = [repo_key, issue_id]
    _where += _entity_type_where(entity_type, _params)
    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                f"SELECT result FROM events WHERE {_where} ORDER BY seq DESC LIMIT 1",
                _params
            )
            row = c.fetchone()
            return (row[0] or "")[:500] if row else ""
        except Exception:
            return ""




# ====== Issue #4088：评论派发层幂等守卫（event_seq + comment_id）======

# 幂等命中原因（result/skipped 出参 + event_skipped 留痕共用同一措辞）
COMMENT_DISPATCH_IDEMPOTENT_REASON = "duplicate_comment_dispatch"
# 重试窗口默认 3600s：分钟级抖动重试/重放集中窗口内同一评论对同一 Agent 只
# 送达一次；env GRAPE_COMMENT_DISPATCH_GUARD_WINDOW_SECONDS 可参数化，<=0 关闭
COMMENT_DISPATCH_GUARD_DEFAULT_WINDOW_SECONDS = 3600.0


def comment_dispatch_guard_window_seconds() -> float:
    """派发守卫重试窗口（秒）。默认 3600；<=0 关闭守卫（旁路放行）。"""
    import os as _os
    raw = _os.environ.get("GRAPE_COMMENT_DISPATCH_GUARD_WINDOW_SECONDS", "")
    if raw not in (None, ""):
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            log.warning("grape_t_comment_dispatch_guard: invalid GRAPE_COMMENT_DISPATCH_GUARD_WINDOW_SECONDS=%r, "
                        "falling back to %ss", raw, COMMENT_DISPATCH_GUARD_DEFAULT_WINDOW_SECONDS)
    return COMMENT_DISPATCH_GUARD_DEFAULT_WINDOW_SECONDS


def claim_comment_dispatch_guard(repo_key: str, agent_type: str, comment_id: str,
                                  event_seq: int = 0) -> bool:
    """派发前原子抢占 (repo, agent, comment_id) 幂等守卫；True=抢占成功可派发。

    同一 db_lock 临界区内先清理本键的过期行（窗口外旧守卫不阻断新派发），再
    INSERT OR IGNORE 抢占——跨线程/跨进程并发同键仅一次成功（PK 唯一约束）。
    fail-open：窗口关闭（<=0）或键不全（无 cid/agent）时放行，保持既有行为。
    """
    window = comment_dispatch_guard_window_seconds()
    if window <= 0 or not (repo_key and agent_type and comment_id):
        return True
    try:
        _cutoff = _utc_now_str(-int(window))
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_comment_dispatch_guard WHERE repo_key=? AND agent_type=? "
                "AND comment_id=? AND created_at < ?",
                (repo_key, agent_type, comment_id, _cutoff))
            c.execute(
                "INSERT OR IGNORE INTO grape_t_comment_dispatch_guard "
                "(repo_key, agent_type, comment_id, event_seq, task_id, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (repo_key, agent_type, comment_id, int(event_seq or 0), "", _utc_now_str()))
            ok = c.rowcount == 1
            if not ok:
                # Issue #5480：failed/cancelled/timeout 允许立即重派。既有守卫在窗口内
                # 一律拦截，会把「首派失败后的重投」当成重复派发丢弃。这里读取守卫绑定
                # 事件的真实状态：失败/取消/超时态 → 原子回收守卫后重新抢占；
                # 活跃/完成态（含尚未绑定 event_seq=0 的在途占位、事件暂不可见）仍判重复。
                c.execute(
                    "SELECT event_seq FROM grape_t_comment_dispatch_guard "
                    "WHERE repo_key=? AND agent_type=? AND comment_id=? LIMIT 1",
                    (repo_key, agent_type, comment_id))
                _g = c.fetchone()
                _bound_seq = int((_g[0] if _g else 0) or 0)
                _retryable = False
                if _bound_seq > 0:
                    c.execute("SELECT status FROM events WHERE seq=? LIMIT 1",
                              (_bound_seq,))
                    _er = c.fetchone()
                    # 失败态口径与 fingerprint 台账
                    # （a2a_dispatch_idempotency._claim_dispatch_fingerprint_impl）
                    # 收敛：绑定事件「不存在」或显式 failed/cancelled/timeout →
                    # 回收守卫并允许立即重派；活跃/完成态仍判重复。
                    # 本守卫仅由 pipeline 以 event_seq=seq 调用（事件行已先落库），
                    # 因此「绑定事件行不存在」不可能是并发在途/守卫先于事件写入，
                    # 只能是旧事件已被清理/删除——若不回收，窗口内会吞掉合法重派。
                    # event_seq=0 的在途占位（_bound_seq<=0）保持拦截。
                    if _er is None:
                        _retryable = True
                    elif str(_er[0] or "").strip().lower() in (
                            "failed", "cancelled", "canceled", "timeout"):
                        _retryable = True
                if _retryable:
                    c.execute(
                        "DELETE FROM grape_t_comment_dispatch_guard "
                        "WHERE repo_key=? AND agent_type=? AND comment_id=? AND event_seq=?",
                        (repo_key, agent_type, comment_id, _bound_seq))
                    c.execute(
                        "INSERT OR IGNORE INTO grape_t_comment_dispatch_guard "
                        "(repo_key, agent_type, comment_id, event_seq, task_id, created_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (repo_key, agent_type, comment_id, int(event_seq or 0), "",
                         _utc_now_str()))
                    ok = c.rowcount == 1
            db.commit()
        return ok
    except Exception as e:
        # 守卫故障不阻断派发主链路（fail-open），异常留日志供排障
        log.warning(f"claim_comment_dispatch_guard failed ({repo_key}/{agent_type}/"
                    f"{comment_id}): {e}")
        return True


def find_comment_dispatch_guard_hit(repo_key: str, agent_type: str,
                                    comment_id: str) -> dict:
    """窗口内命中已有派发守卫 → 返回 {event_seq, task_id, created_at}；否则 {}。"""
    window = comment_dispatch_guard_window_seconds()
    if window <= 0 or not (repo_key and agent_type and comment_id):
        return {}
    try:
        _cutoff = _utc_now_str(-int(window))
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT event_seq, task_id, created_at FROM grape_t_comment_dispatch_guard "
                "WHERE repo_key=? AND agent_type=? AND comment_id=?",
                (repo_key, agent_type, comment_id))
            row = c.fetchone()
        if not row or (row[2] or "") < _cutoff:
            return {}
        return {"event_seq": int(row[0] or 0), "task_id": row[1] or "",
                "created_at": row[2] or ""}
    except Exception as e:
        log.warning(f"find_comment_dispatch_guard_hit failed ({repo_key}/{agent_type}/"
                    f"{comment_id}): {e}")
        return {}


def comment_dispatch_guard_allows_redispatch(repo_key: str, agent_type: str,
                                             comment_id: str, seq: int) -> dict:
    """重派侧判定：同 seq（本事件自身恢复）放行；跨 seq 命中拒绝并回显命中 seq。

    返回 {"allowed": bool, "hit_seq": int}——跨 seq 命中意味着同一评论已有
    首派事件（hit_seq），重派当前事件会重复送达同一 Agent，应改派 hit_seq。
    """
    hit = find_comment_dispatch_guard_hit(repo_key, agent_type, comment_id)
    if not hit:
        return {"allowed": True, "hit_seq": 0}
    hit_seq = int(hit.get("event_seq") or 0)
    if hit_seq == int(seq or 0):
        return {"allowed": True, "hit_seq": hit_seq}
    return {"allowed": False, "hit_seq": hit_seq}


def mark_comment_dispatch_skipped(seq: int, note: str) -> bool:
    """派发幂等命中短路：事件行标 skipped + 落 result 依据（终态不覆盖）。

    与 ``update_event_status`` 的差异：skipped 非终态走裸 UPDATE 会丢 result，
    这里 status/result 一次写入，且对已终态/已 skipped 的行幂等跳过。
    """
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE events SET status='skipped', result=? WHERE seq=? "
                "AND status NOT IN ('completed','failed','cancelled','skipped','takeover')",
                (note, seq))
            ok = c.rowcount == 1
            db.commit()
        return ok
    except Exception as e:
        log.warning(f"mark_comment_dispatch_skipped failed seq={seq}: {e}")
        return False


def release_comment_dispatch_guard_by_seq(seq: int) -> int:
    """接管跳过等「未真正派发」路径：按首派事件 seq 释放派发守卫。

    与终态释放不同：成功派发/终态后守卫必须保留（窗口内去重），因此本 helper
    只供「事件未派发」的接管跳过路径调用，避免残留守卫在窗口内吞掉重投。
    """
    if int(seq or 0) <= 0:
        return 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_comment_dispatch_guard WHERE event_seq=?",
                      (int(seq),))
            _n = c.rowcount
            db.commit()
        return _n
    except Exception as e:
        log.warning(f"release_comment_dispatch_guard_by_seq failed seq={seq}: {e}")
        return 0


def purge_stale_comment_dispatch_guards() -> int:
    """TTL 兜底清理派发守卫过期行（窗口外允许重新派发）。

    与 ``purge_stale_event_guards`` 同口径：跳过有运行中 task 的守卫——
    窗口 3600s 可能短于长任务时长，误清理后重投会再建任务段，与「命中不新建
    任务段」目标冲突。
    """
    window = comment_dispatch_guard_window_seconds()
    if window <= 0:
        return 0
    try:
        _cutoff = _utc_now_str(-int(window))
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_comment_dispatch_guard WHERE created_at < ? "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM agent_tasks t "
                "  WHERE t.status IN ('dispatched','running') "
                "  AND t.event_seq = grape_t_comment_dispatch_guard.event_seq"
                ")",
                (_cutoff,))
            _n = c.rowcount
            db.commit()
        return _n
    except Exception as e:
        log.warning(f"purge_stale_comment_dispatch_guards failed: {e}")
        return 0


from src.kernel.runs_dedupe_metrics import dedupe_inc  # noqa: E402 - 模块级计数（架构闸 B-4）

# ====== Issue #4385：PR 审查 fan-out 去重原子抢占守卫 ======
# 判重扫描（events payload）与事件落库不在同一事务 → 并发相同 webhook 可同时
# 判空并重复派发（阶段守卫只按 (repo, issue, agent) 互斥，不覆盖同 agent 不同
# 去重键的在途窗口）。
# 本守卫以 (repo_key, dedupe_hash) 唯一约束做 INSERT OR IGNORE 原子抢占：
# 并发同键只有一方 claimed；同一事件两通道复用同一 claim_token 视为自身登记，
# 不重复留痕。事件账本仍是窗口去重/报告复用的状态来源，本守卫只补 in-flight 互斥。


def _pr_review_dedupe_hash(dedupe_key: str) -> str:
    import hashlib
    return hashlib.sha256(str(dedupe_key or "").encode("utf-8")).hexdigest()


def find_pr_review_dedupe_guard(repo_key: str, dedupe_key: str) -> dict:
    """读取键的当前守卫行（窗口外视为不存在），返回 {claim_token, created_at, dedupe_key}。"""
    if not (repo_key and dedupe_key):
        return {}
    try:
        _hash = _pr_review_dedupe_hash(dedupe_key)
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT dedupe_key, claim_token, created_at FROM grape_t_pr_review_dedupe_guard "
                "WHERE repo_key=? AND dedupe_hash=?", (repo_key, _hash))
            row = c.fetchone()
        if not row:
            return {}
        return {"dedupe_key": row[0] or "", "claim_token": row[1] or "",
                "created_at": row[2] or ""}
    except Exception as e:
        log.warning(f"find_pr_review_dedupe_guard failed ({repo_key}): {e}")
        return {}


def claim_pr_review_dedupe_guard(repo_key: str, dedupe_key: str, window_seconds: int,
                                 claim_token: str, expected_claim_token: str = "",
                                 expected_created_at: str = "") -> dict:
    """原子抢占 PR 审查去重键；返回 claimed/own/hit_* 判定字典。

    - claimed=True：本次抢占成功（首次或同一 claim_token 的两通道重入），可派发；
    - claimed=False：窗口内已有其他事件的抢占（in-flight 或活跃），按去重命中处理，
      hit_* 回显守卫行信息（事件 seq 由调用方的事件账本扫描补足）。

    expected_claim_token：仅当调用方已确认该键的既有事件均为可重派终态
    （failed/cancelled/timeout）时传入，用于「条件窃取」过期/失败守卫——UPDATE
    以旧 token 为条件，避免误抢并发新事件的合法抢占。期望值必须取自账本里登记
    事件记录的旧 claim_token（payload `_pr_review_dedupe_claim_token`），禁止读
    当前守卫行：SELECT 与 UPDATE 同锁恒相等会让条件窃取退化为无条件窃取
    （Issue #4385 QA 第三轮 Required）。expected_created_at 留空（token 已精确）。
    窗口外守卫先删后插。
    fail-open：键不全/窗口关闭/异常均放行，去重是优化项不得阻断派发。
    """
    _allow = {"claimed": True, "own": True, "hit_seq": 0, "hit_created_at": "",
              "hit_claim_token": "", "hit_key": dedupe_key}
    if not (repo_key and dedupe_key and claim_token) or int(window_seconds or 0) <= 0:
        return _allow
    _hash = _pr_review_dedupe_hash(dedupe_key)
    _now = _utc_now_str()
    _cutoff = _utc_now_str(-int(window_seconds))
    try:
        with db_lock:
            c = db.cursor()
            # 窗口外旧守卫先清理（自然失效），再原子抢占
            c.execute(
                "DELETE FROM grape_t_pr_review_dedupe_guard "
                "WHERE repo_key=? AND dedupe_hash=? AND created_at < ?",
                (repo_key, _hash, _cutoff))
            c.execute(
                "INSERT OR IGNORE INTO grape_t_pr_review_dedupe_guard "
                "(repo_key, dedupe_hash, dedupe_key, claim_token, created_at) "
                "VALUES (?,?,?,?,?)",
                (repo_key, _hash, dedupe_key, claim_token, _now))
            if c.rowcount == 1:
                dedupe_inc("claimed")
                db.commit()
                return {"claimed": True, "own": True, "hit_seq": 0, "hit_created_at": "",
                        "hit_claim_token": claim_token, "hit_key": dedupe_key}
            c.execute(
                "SELECT dedupe_key, claim_token, created_at FROM grape_t_pr_review_dedupe_guard "
                "WHERE repo_key=? AND dedupe_hash=?", (repo_key, _hash))
            row = c.fetchone()
            if row:
                _key, _token, _created = row[0] or "", row[1] or "", row[2] or ""
                # 同一事件的两通道（1.5 预派发 + 主路由）复用 claim_token → 自身登记
                if _token and _token == claim_token:
                    dedupe_inc("claimed")
                    db.commit()
                    return {"claimed": True, "own": True, "hit_seq": 0,
                            "hit_created_at": _created, "hit_claim_token": _token,
                            "hit_key": _key or dedupe_key}
                # 仅按调用方已观测到的旧行做条件窃取（失败终态允许立即重派）
                if (expected_claim_token and _token == expected_claim_token
                        and (not expected_created_at or _created == expected_created_at)):
                    c.execute(
                        "UPDATE grape_t_pr_review_dedupe_guard SET claim_token=?, created_at=? "
                        "WHERE repo_key=? AND dedupe_hash=? AND claim_token=? AND created_at=?",
                        (claim_token, _now, repo_key, _hash, _token, _created))
                    if c.rowcount == 1:
                        db.commit()
                        dedupe_inc("claimed")
                        return {"claimed": True, "own": True, "hit_seq": 0,
                                "hit_created_at": _now, "hit_claim_token": claim_token,
                                "hit_key": _key or dedupe_key}
                    # 窃取失败（被新事件抢占）→ 重读命中行
                    c.execute(
                        "SELECT dedupe_key, claim_token, created_at FROM "
                        "grape_t_pr_review_dedupe_guard WHERE repo_key=? AND dedupe_hash=?",
                        (repo_key, _hash))
                    row = c.fetchone()
                    if row:
                        _key, _token, _created = row[0] or "", row[1] or "", row[2] or ""
                db.commit()
                dedupe_inc("duplicate_hit")
                return {"claimed": False, "own": False, "hit_seq": 0,
                        "hit_created_at": _created, "hit_claim_token": _token,
                        "hit_key": _key or dedupe_key}
            db.commit()
            # 守卫行在 INSERT IGNORE 后被并发删除（窗口清理/释放）→ fail-open 放行
            return _allow
    except Exception as e:
        log.warning(f"claim_pr_review_dedupe_guard failed ({repo_key}/{dedupe_key}): {e}")
        dedupe_inc("error")
        return _allow


def purge_stale_pr_review_dedupe_guards(window_seconds: int = 0) -> int:
    """TTL 兜底清理 PR 审查去重守卫过期行（窗口外允许重新派发）。

    窗口外守卫不阻断新派发（claim 前先删过期行），这里只回收历史键，
    避免 head_sha 轮转导致行无限增长；事件账本仍是窗口内去重的权威来源。
    window_seconds<=0 时按 PR_REVIEW_DEDUPE_WINDOW_SECONDS 口径读取（默认 600，
    300–600 clamp）；调用方也可显式传窗口（与闸门同源，避免双处解析漂移）。
    """
    window = int(window_seconds or 0)
    if window <= 0:
        raw = (os.environ.get("PR_REVIEW_DEDUPE_WINDOW_SECONDS") or "").strip()
        try:
            window = int(raw) if raw else 600
        except ValueError:
            window = 600
        window = max(300, min(600, window))
    if window <= 0:
        return 0
    try:
        _cutoff = _utc_now_str(-int(window))
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_pr_review_dedupe_guard WHERE created_at < ?",
                (_cutoff,))
            _n = c.rowcount
            db.commit()
        return _n
    except Exception as e:
        log.warning(f"purge_stale_pr_review_dedupe_guards failed: {e}")
        return 0


def purge_stale_pr_review_dedupe_keys(window_seconds: int = 0) -> int:
    """TTL 兜底清理 PR 审查去重账本窗口外行（Issue #7083）。

    账本查询只命中近窗口登记；窗口外行对判重零贡献，而每个 PR 推送的 head/skill
    组合都会新增行，不回收则无界累积。清理口径与守卫表一致：窗口外即过期。
    window_seconds<=0 时按 PR_REVIEW_DEDUPE_WINDOW_SECONDS 口径读取（默认 600，
    300–600 clamp）。失败仅告警、返回 0，不影响派发。
    """
    window = int(window_seconds or 0)
    if window <= 0:
        raw = (os.environ.get("PR_REVIEW_DEDUPE_WINDOW_SECONDS") or "").strip()
        try:
            window = int(raw) if raw else 600
        except ValueError:
            window = 600
        window = max(300, min(600, window))
    if window <= 0:
        return 0
    try:
        _cutoff = _utc_now_str(-int(window))
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_pr_review_dedupe_keys WHERE created_at < ?",
                (_cutoff,))
            _n = c.rowcount
            db.commit()
        return _n
    except Exception as e:
        log.warning(f"purge_stale_pr_review_dedupe_keys failed: {e}")
        return 0


def register_pr_review_dedupe_keys(repo_key: str, payload: dict,
                                   event_seq: int) -> bool:
    """公开写入口：把 PR 审查去重键登记进账本表（Issue #7083，CS1-20）。

    自身管理 ``db_lock`` 与事务，调用方不再需要直接操作私有函数与连接对象。
    返回 True 表示写入成功（或 payload 无键的 no-op），False 表示写入失败。
    """
    if not event_seq or not isinstance(payload, dict):
        return True
    try:
        with db_lock:
            c = db.cursor()
            _register_pr_review_dedupe_keys(c, repo_key, payload, int(event_seq))
            db.commit()
        return True
    except Exception as e:  # noqa: BLE001 - 账本故障 fail-open
        log.warning(f"register_pr_review_dedupe_keys failed repo={repo_key} "
                    f"seq={event_seq}: {e}")
        return False


# ===== Issue #4366：events.agent_logs append-only 子表（写侧）=====
#
# 生产根因：report_messages 曾在进程级全局 db_lock 内对 events.agent_logs 做
# 「SELECT 全量 → 拼接 → UPDATE 整列」，单行最大 833KB；四主控并发回报时整列重写
# + InnoDB 行锁排队 → db_lock 持有 78–121s（252 slow wait / 819 次 499 / 212 次 502）。
#
# 这里改为只 INSERT 到 grape_t_event_agent_logs（PK(event_seq, idx)），上限用窗口
# DELETE 维持：<=500 行且 <=256KB，单条 data 序列化 >8KB 截断（truncated=1）。
# 旧列 events.agent_logs 不再被本路径 UPDATE；读侧 get_agent_logs 与旧列合并（去重后按上限裁剪）。

EVENT_AGENT_LOGS_TABLE = "grape_t_event_agent_logs"
AGENT_LOGS_MAX_ROWS = 500
AGENT_LOGS_MAX_BYTES = 262_144
AGENT_LOG_ENTRY_MAX_BYTES = 8 * 1024

#: Required-3：可重试的并发冲突。UNIQUE/1062 = 同事件并发抢 (event_seq, idx)；
#: InnoDB 1213（死锁）/1205（等锁超时）是多主并发写同一 idx 区间时的常态，
#: 之前漏在重试条件外 → 整批 agent_logs 静默丢弃。
_APPEND_RETRYABLE = ("UNIQUE", "Duplicate", "1062", "1213", "1205")

#: 追加批次彻底丢弃次数（观测/测试用；Prometheus 由进程指标另行采集）。
_APPEND_DROP_COUNT = 0


def agent_logs_append_drop_count() -> int:
    """append_event_agent_logs 重试耗尽后丢弃的批次数（单调递增）。"""
    return _APPEND_DROP_COUNT


def _agent_log_serialize(data) -> tuple[str, int]:
    """单条 data → (JSON 文本, truncated)。超 8KB 截断并标注。"""
    try:
        raw = json.dumps(data, ensure_ascii=False, default=str)
    except Exception:
        raw = str(data)
    if len(raw.encode("utf-8")) <= AGENT_LOG_ENTRY_MAX_BYTES:
        return raw, 0
    cut = raw.encode("utf-8")[:AGENT_LOG_ENTRY_MAX_BYTES]
    while True:
        try:
            return cut.decode("utf-8"), 1
        except UnicodeDecodeError:
            cut = cut[:-1]





def _agent_logs_trim(c, event_seq: int) -> None:
    """按 500 条 / 256KB 窗口裁剪（从最旧删）。"""
    row = c.execute(
        f"SELECT MAX(idx) FROM {EVENT_AGENT_LOGS_TABLE} WHERE event_seq=?",
        (event_seq,)).fetchone()
    max_idx = int((row[0] if row else 0) or 0)
    if max_idx > AGENT_LOGS_MAX_ROWS:
        c.execute(
            f"DELETE FROM {EVENT_AGENT_LOGS_TABLE} WHERE event_seq=? AND idx <= ?",
            (event_seq, max_idx - AGENT_LOGS_MAX_ROWS))
    rows = c.execute(
        f"SELECT idx, LENGTH(data) FROM {EVENT_AGENT_LOGS_TABLE} "
        "WHERE event_seq=? ORDER BY idx ASC", (event_seq,)).fetchall()
    total = sum(int(r[1] or 0) for r in rows)
    for r in rows:
        if total <= AGENT_LOGS_MAX_BYTES:
            break
        c.execute(
            f"DELETE FROM {EVENT_AGENT_LOGS_TABLE} WHERE event_seq=? AND idx=?",
            (event_seq, int(r[0])))
        total -= int(r[1] or 0)


def append_event_agent_logs(event_seq: int, logs: list) -> int:
    """把一批执行消息追加到 agent_logs 子表（Issue #4366）。

    - 只 INSERT/DELETE，不读旧列、不整列重写；
    - 批内保持顺序（idx = MAX(idx)+1 起递增）；并发撞号时整批回滚后按新 MAX 重试 ≤3；
    - 写入后维持 <=500 条 / <=256KB 窗口；
    - 用 runtime 域锁（`db_lock` 来自 `db_pair("runtime")`，与进程级
      `session_manager.db_lock` 是两把不同的锁），不占全局锁。
    返回写入条数（失败返回 0，调用方仅告警不阻断 messages 主流程）。
    """
    global _APPEND_DROP_COUNT
    entries = [m for m in (logs or []) if isinstance(m, dict)]
    if not entries or not event_seq:
        return 0
    rows = []
    for m in entries:
        raw, truncated = _agent_log_serialize(m.get("data"))
        rows.append((str(m.get("type") or "log")[:64], str(m.get("ts") or "")[:64],
                     raw, truncated))
    for attempt in range(3):
        try:
            with db_lock:
                c = db.cursor()
                row = c.execute(
                    f"SELECT MAX(idx) FROM {EVENT_AGENT_LOGS_TABLE} WHERE event_seq=?",
                    (event_seq,)).fetchone()
                base = int((row[0] if row else 0) or 0)
                payload = [(event_seq, base + i + 1, t, ts, data, tr)
                           for i, (t, ts, data, tr) in enumerate(rows)]
                if hasattr(c, "executemany"):
                    c.executemany(
                        f"INSERT INTO {EVENT_AGENT_LOGS_TABLE} "
                        "(event_seq, idx, type, ts, data, truncated) VALUES (?,?,?,?,?,?)",
                        payload)
                else:  # pragma: no cover - 兼容极简游标
                    for p in payload:
                        c.execute(
                            f"INSERT INTO {EVENT_AGENT_LOGS_TABLE} "
                            "(event_seq, idx, type, ts, data, truncated) VALUES (?,?,?,?,?,?)",
                            p)
                _agent_logs_trim(c, event_seq)
                db.commit()
                return len(payload)
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            # 并发冲突（撞号/死锁/等锁超时）：重新取 MAX 退避再试，最多 3 次
            if attempt < 2 and any(tok in str(e) for tok in _APPEND_RETRYABLE):
                time.sleep(0.05 * (2 ** attempt))
                continue
            _APPEND_DROP_COUNT += 1
            log.warning(
                f"append_event_agent_logs seq={event_seq} dropped batch "
                f"n={len(rows)} drops_total={_APPEND_DROP_COUNT}: {e}")
            return 0
    return 0


def _agent_log_row_item(r: tuple) -> dict:
    """子表行 ``(idx, type, ts, data, truncated)`` → 日志条目。"""
    _idx, etype, ts, raw, tr = r
    item = {"type": str(etype or "log"), "data": None, "ts": str(ts or "")}
    try:
        item["data"] = json.loads(raw) if raw not in (None, "") else raw
    except Exception:
        item["data"] = raw
    if tr:
        item["truncated"] = True
    return item


def _agent_log_key(item: dict) -> tuple:
    """合并去重键：type + ts（旧列用 ``time``）+ data 序列化。

    带上 data 是为了在 ``ts`` 缺失/相同（升级期早期日志、同批消息）时不误删
    不同内容的条目；仅折叠真正的同一条重复记录。
    """
    try:
        _data = json.dumps(item.get("data"), ensure_ascii=False, default=str, sort_keys=True)
    except Exception:
        _data = str(item.get("data"))
    return (str(item.get("type") or "log"),
            str(item.get("ts") or item.get("time") or ""),
            _data)


def _agent_logs_from_legacy_items(raw) -> list[dict]:
    """旧列（JSON 数组）→ 日志条目列表（不裁剪）。"""
    if not raw:
        return []
    try:
        logs = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    if not isinstance(logs, list):
        return []
    return [entry if isinstance(entry, dict) else {"type": "log", "data": entry}
            for entry in logs]


def _merge_agent_logs(legacy_items: list, sub_items: list,
                      max_bytes: int, max_rows: int) -> tuple[list, bool]:
    """Required-1：旧列与子表**合并**（不再二选一）。

    旧列条目在前、子表条目在后，按 ``(type, ts)`` 去重；再按条数/字节上限从最新
    往回裁剪。这样 direct 终态写入的标注（技能物化降级 / ``SKILL_CONSISTENCY_KEY`` /
    ``BOT_USERNAME_SOURCE``）与升级期早期日志都不会因「子表非空」被静默丢读。
    """
    seen = set()
    combined: list[dict] = []
    for item in list(legacy_items) + list(sub_items):
        key = _agent_log_key(item)
        if key in seen:
            continue
        seen.add(key)
        combined.append(item)
    truncated = len(combined) > max_rows
    combined = combined[-max_rows:]
    kept: list[dict] = []
    total = 0
    for item in reversed(combined):
        size = len(json.dumps(item, ensure_ascii=False, default=str).encode("utf-8"))
        if kept and total + size > max_bytes:
            truncated = True
            break
        kept.append(item)
        total += size
    kept.reverse()
    if any(it.get("truncated") for it in kept):
        truncated = True
    return kept, truncated


def get_agent_logs(event_seq: int, max_bytes: int = AGENT_LOGS_MAX_BYTES,
                   max_rows: int = AGENT_LOGS_MAX_ROWS, reader=None) -> tuple[list, bool]:
    """读事件处理记录（Issue #4366）：子表 + 旧列**合并**后按上限投影。

    返回 (logs, truncated)。单次读 <= max_rows 条且 <= max_bytes 字节（先到为准）。
    Required-1：旧列与子表都有数据时按时间序合并（旧列在前、``(type, ts)`` 去重），
    避免 direct 路径终态标注与升级期早期日志在子表非空时不可见。
    """
    if not event_seq:
        return [], False

    def _read_logs(c):
        rows = c.execute(
            f"SELECT idx, type, ts, data, truncated FROM {EVENT_AGENT_LOGS_TABLE} "
            "WHERE event_seq=? ORDER BY idx DESC LIMIT ?",
            (event_seq, max_rows + 1)).fetchall()
        row = c.execute(
            "SELECT agent_logs FROM events WHERE seq=?", (event_seq,)).fetchone()
        return rows, row

    try:
        if reader is not None:
            with reader() as c:
                rows, row = _read_logs(c)
        else:
            with db_lock:
                rows, row = _read_logs(db.cursor())
        sub_items = [_agent_log_row_item(r) for r in reversed(rows)]
        legacy_items = _agent_logs_from_legacy_items(row[0] if row else None)
        return _merge_agent_logs(legacy_items, sub_items, max_bytes, max_rows)
    except Exception as e:
        log.warning(f"get_agent_logs seq={event_seq} failed: {e}")
        return [], False


def get_agent_logs_map(event_seqs, max_bytes: int = AGENT_LOGS_MAX_BYTES,
                       max_rows: int = AGENT_LOGS_MAX_ROWS) -> dict:
    """批量版 get_agent_logs：seqs -> (logs, truncated)。用于事件列表按需补日志。

    Required-1：每条事件同样把旧列与子表合并（旧列在前、``(type, ts)`` 去重），
    不再「有子表行就完全不看旧列」。
    """
    seqs = [int(s) for s in (event_seqs or []) if s]
    out: dict[int, tuple[list, bool]] = {s: ([], False) for s in seqs}
    if not seqs:
        return out
    try:
        placeholders = ",".join("?" * len(seqs))
        with db_lock:
            c = db.cursor()
            rows = c.execute(
                f"SELECT event_seq, idx, type, ts, data, truncated FROM {EVENT_AGENT_LOGS_TABLE} "
                f"WHERE event_seq IN ({placeholders}) ORDER BY event_seq, idx DESC",
                seqs).fetchall()
            grouped: dict[int, list] = {}
            for r in rows:
                grouped.setdefault(int(r[0]), []).append(r[1:])
            lrows = c.execute(
                f"SELECT seq, agent_logs FROM events WHERE seq IN ({placeholders})",
                seqs).fetchall()
            legacy: dict = {int(r[0]): r[1] for r in lrows}
        for s in seqs:
            sub_items = [_agent_log_row_item(r) for r in reversed(grouped.get(s, []))]
            legacy_items = _agent_logs_from_legacy_items(legacy.get(s))
            out[s] = _merge_agent_logs(legacy_items, sub_items, max_bytes, max_rows)
        return out
    except Exception as e:
        log.warning(f"get_agent_logs_map failed n={len(seqs)}: {e}")
        return out


# ====== Restored functions (lost in batch squash) ======

FORCE_REPLAYABLE_STATUSES = ("completed", "failed", "cancelled", "superseded")

def _repo_org_id(repo_key: str) -> str:
    """事件落库的 org 归属；必须在 runtime 域锁外调用（Issue #6711 锁序）。

    managed_repos 读在 mgmt 侧持进程级 session db_lock，在 runtime 域锁内取即
    跨锁族嵌套（锁序护栏禁止的形态）。读取失败按未归属处理——事件写入不因
    mgmt 读抖动失败。
    """
    try:
        from src.domains.mgmt.public import get_org_id_by_repo_key
        return str(get_org_id_by_repo_key(repo_key) or "")
    except Exception as e:
        log.warning(f"event org prefetch failed repo={repo_key}: {e}")
        return ""

A2A_ACTIVE_EVENT_STATUSES = ("queued", "running", "dispatched")

_A2A_INTENT_KEYS = ("intent", "target_node")

def a2a_event_round(payload) -> int:
    if not isinstance(payload, dict):
        return 0
    for key in ("source_event_seq", "source_seq", "ref_seq"):
        try:
            value = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0

def a2a_intent_conflict(existing_payload, new_payload) -> bool:
    if not isinstance(existing_payload, dict) or not isinstance(new_payload, dict):
        return False
    for key in ("fingerprint", "dispatch_fingerprint"):
        _old = str(existing_payload.get(key) or "").strip()
        _new = str(new_payload.get(key) or "").strip()
        if _old and _new and _old != _new:
            return True
    for key in _A2A_INTENT_KEYS:
        _old = str(existing_payload.get(key) or "").strip().lower()
        _new = str(new_payload.get(key) or "").strip().lower()
        if _old and _new and _old != _new:
            return True
    _new_pairs_existing_handoff = (
        bool(new_payload.get("auto_advance"))
        and not bool(existing_payload.get("auto_advance")))
    if not _new_pairs_existing_handoff:
        _old_ctx = str(existing_payload.get("context") or "").strip()
        _new_ctx = str(new_payload.get("context") or "").strip()
        if _old_ctx and _new_ctx and _old_ctx != _new_ctx:
            return True
    return False

def find_active_round_a2a(repo_key: str, issue_id: str, agent: str,
                          exclude_seq: int = 0) -> list:
    if not repo_key or not issue_id or not agent:
        return []
    _issue_ref = issue_id if str(issue_id).startswith("#") else f"#{issue_id}"
    _marks = ",".join(["?"] * len(A2A_ACTIVE_EVENT_STATUSES))
    out = []
    try:
        with runtime_read(db) as c:
            c.execute(
                "SELECT seq, status, payload FROM events WHERE repo_key=? AND issue_id=? "
                "AND agent_type=? AND event_type='a2a_event' "
                f"AND status IN ({_marks}) ORDER BY seq DESC",
                (repo_key, _issue_ref, agent, *A2A_ACTIVE_EVENT_STATUSES))
            for _seq, _status, _raw in (c.fetchall() or []):
                if exclude_seq and int(_seq) == int(exclude_seq):
                    continue
                try:
                    _payload = json.loads(_raw or "{}")
                except Exception:
                    _payload = {}
                if not isinstance(_payload, dict):
                    _payload = {}
                out.append({"seq": int(_seq), "status": _status or "",
                            "round": a2a_event_round(_payload),
                            "payload": _payload})
    except Exception as e:
        log.warning(f"find_active_round_a2a failed repo={repo_key} "
                    f"issue={issue_id} agent={agent}: {e}")
    return out

def prepare_a2a_round_dedup(repo_key: str, issue_id: str, agent: str, payload: dict,
                            exclude_seq: int = 0,
                            allow_supersede: bool = True) -> dict:
    _round = a2a_event_round(payload)
    if not _round:
        return {"round": 0, "reuse_seq": 0, "reuse_status": "",
                "supersede_seqs": []}
    _active = find_active_round_a2a(repo_key, issue_id, agent, exclude_seq=exclude_seq)
    if not _active:
        return {"round": _round, "reuse_seq": 0, "reuse_status": "",
                "supersede_seqs": []}
    for item in _active:
        if item.get("round") != _round:
            continue
        if a2a_intent_conflict(item.get("payload") or {}, payload):
            continue
        return {"round": _round, "reuse_seq": int(item["seq"]),
                "reuse_status": item.get("status") or "",
                "supersede_seqs": []}
    _supersede = [int(i["seq"]) for i in _active] if allow_supersede else []
    return {"round": _round, "reuse_seq": 0, "reuse_status": "",
            "supersede_seqs": _supersede}

def supersede_a2a_round(old_seqs, new_seq: int, reason: str = "",
                        exclude_new: bool = True) -> list:
    if not new_seq:
        return []
    from src.kernel.a2a_round_metrics import superseded_inc
    done = []
    for _old_seq in old_seqs or []:
        _old = int(_old_seq or 0)
        if _old <= 0 or (exclude_new and _old == int(new_seq)):
            continue
        if not mark_event_superseded(
                _old, int(new_seq), reason=reason or "same_issue_agent_new_round",
                allow_active=True):
            continue
        superseded_inc(reason or "same_issue_agent_new_round")
        done.append(_old)
    return done

def link_superseded_by(old_seq: int, new_seq: int, reason: str = "") -> bool:
    if not old_seq or not new_seq:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT payload FROM events WHERE seq=?", (old_seq,))
            row = c.fetchone()
            if not row:
                return False
            try:
                _payload = json.loads(row[0] or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            _payload["superseded_by_seq"] = int(new_seq)
            if reason:
                _payload["superseded_reason"] = reason[:200]
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(_payload, ensure_ascii=False), old_seq))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"link_superseded_by failed old={old_seq} new={new_seq}: {e}")
        return False

def bind_stage_guard_seq_on_cursor(c, repo_key: str, issue_id: str,
                                   agent_type: str, seq: int, *,
                                   previous_seq: int = 0) -> None:
    """在调用方事务内把阶段守卫绑定到新事件 seq；调用方负责 commit。"""
    _seq = int(seq or 0)
    if _seq <= 0:
        return
    iid = issue_id or "#0"
    c.execute(
        "INSERT OR IGNORE INTO event_active_guard "
        "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,?,?)",
        (repo_key, iid, agent_type, _seq, utc_now_iso()))
    c.execute(
        "UPDATE event_active_guard SET seq=? WHERE repo_key=? AND issue_id=? "
        "AND agent_type=? AND (seq=0 OR seq=?)",
        (_seq, repo_key, iid, agent_type, int(previous_seq or 0)))

def stamp_superseded_by_seq_on_cursor(c, seqs, superseded_by_seq: int) -> None:
    """把本事务收口事件的 ``superseded_by_seq`` 指向最终落库的新事件 seq。"""
    try:
        _sup_seq = int(superseded_by_seq or 0)
    except (TypeError, ValueError):
        return
    if _sup_seq <= 0:
        return
    for _s in (seqs or ()):
        try:
            _seq = int(_s)
        except (TypeError, ValueError):
            continue
        if _seq <= 0:
            continue
        c.execute("SELECT status, payload FROM events WHERE seq=?", (_seq,))
        row = c.fetchone()
        if not row or str(row[0] or "") != "superseded":
            continue
        try:
            _payload = json.loads(row[1] or "{}")
        except Exception:
            _payload = {}
        if not isinstance(_payload, dict):
            _payload = {}
        if _payload.get("superseded_by_seq") == _sup_seq:
            continue
        _payload["superseded_by_seq"] = _sup_seq
        c.execute("UPDATE events SET payload=? WHERE seq=?",
                  (json.dumps(_payload, ensure_ascii=False), _seq))

def find_cross_scene_handoff_for_scene(repo_key: str, issue_id: str,
                                       target_scene_id: str, *,
                                       holder_seq: int = 0) -> dict:
    """查找本单目标场景等于 ``target_scene_id`` 且有效的 cross_scene_handoff。

    命中返回最近一条 ``{seq, target_scene_id, target_node, scene_id}``；无命中或
    查询失败返回 ``{}``。供 a2a 派发在通道被旧域事件占用时判断是否属于明确移交
    的接管范围：``holder_seq`` 为当前旧域持有事件时，仅采纳序号晚于它的移交记录；
    已随失败回滚标记 withdrawn 的移交审计行不再作为接管依据。
    """
    _target = str(target_scene_id or "").strip()
    if not (_target and repo_key):
        return {}
    try:
        _holder = int(holder_seq or 0)
    except (TypeError, ValueError):
        _holder = 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, scene_id, payload FROM events "
                "WHERE repo_key=? AND issue_id=? AND event_type='cross_scene_handoff' "
                "ORDER BY seq DESC LIMIT 20",
                (repo_key, issue_id or "#0"))
            rows = c.fetchall() or []
        for seq, scene_id, payload_raw in rows:
            try:
                _payload = json.loads(payload_raw or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            _row_seq = int(seq or 0)
            if _holder > 0 and _row_seq <= _holder:
                continue
            if _payload.get("handoff_withdrawn"):
                continue
            _payload_target = str(_payload.get("target_scene_id") or "").strip()
            _row_scene = str(scene_id or "").strip()
            if _payload_target == _target or (not _payload_target
                                              and _row_scene == _target):
                return {
                    "seq": _row_seq,
                    "target_scene_id": _payload_target or _row_scene,
                    "target_node": str(_payload.get("target_node") or "").strip(),
                    "scene_id": _row_scene,
                }
        return {}
    except Exception as e:
        log.warning(f"find_cross_scene_handoff_for_scene failed repo={repo_key} "
                    f"issue={issue_id}: {e}")
        return {}

def withdraw_cross_scene_handoff(handoff_seq: int, reason: str = "") -> None:
    """把已回滚的 cross_scene_handoff 审计行标记失效，不再触发后续接管。"""
    try:
        _seq = int(handoff_seq or 0)
    except (TypeError, ValueError):
        return
    if _seq <= 0:
        return
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT payload FROM events WHERE seq=? AND "
                "event_type='cross_scene_handoff'", (_seq,))
            row = c.fetchone()
            if not row:
                return
            try:
                _payload = json.loads(row[0] or "{}")
            except Exception:
                _payload = {}
            if not isinstance(_payload, dict):
                _payload = {}
            _payload["handoff_withdrawn"] = True
            if reason:
                _payload["handoff_withdrawn_reason"] = str(reason)[:200]
            c.execute("UPDATE events SET payload=? WHERE seq=?",
                      (json.dumps(_payload, ensure_ascii=False), _seq))
            db.commit()
    except Exception as e:
        try:
            db.rollback()
        except Exception:
            pass
        log.warning(f"withdraw_cross_scene_handoff failed seq={handoff_seq}: {e}")

def defer_event_capacity_busy(seq: int, *, dispatch: dict | None = None,
                              reason: str = "engine_capacity_busy",
                              defer_seconds: float = 30,
                              bump_attempts: bool = False) -> dict:
    seq = int(seq or 0)
    if seq <= 0:
        return {}
    from datetime import datetime, timedelta, timezone as _tz
    now = datetime.now(_tz.utc)
    now_iso = now.isoformat()
    _defer = max(0.0, float(defer_seconds or 0))
    next_attempt_at = (now + timedelta(seconds=_defer)).isoformat()
    # 来源：A2A_QUEUE_TTL_DEFAULT_SECONDS=86400（24h），排队事件最长保留时长。
    expires_at = (now + timedelta(seconds=86400)).isoformat()
    with db_lock:
        c = db.cursor()
        try:
            row = c.execute(
                "SELECT payload, status FROM events WHERE seq=?", (seq,)).fetchone()
            if not row or str(row[1] or "") not in ("pending", "running", "dispatched", "queued"):
                return {}
            try:
                payload = json.loads(row[0] or "{}")
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            qinfo = payload.get("_capacity_busy")
            if not isinstance(qinfo, dict):
                qinfo = {}
            qinfo.update({
                "state": "queued",
                "reason": reason or "engine_capacity_busy",
                "dispatch": dict(dispatch or qinfo.get("dispatch") or {}),
                "enqueued_at": qinfo.get("enqueued_at") or now_iso,
                "next_attempt_at": next_attempt_at,
                "attempts": int(qinfo.get("attempts") or 0) + (1 if bump_attempts else 0),
                "expires_at": qinfo.get("expires_at") or expires_at,
            })
            payload["_not_before"] = next_attempt_at
            payload["_capacity_busy"] = qinfo
            result = f"[capacity_busy] {reason or 'engine_capacity_busy'}"[:500]
            c.execute(
                "UPDATE events SET status='queued', payload=?, result=?, "
                "started_at='', completed_at='', exit_code=NULL "
                "WHERE seq=? AND status IN ('pending','running','dispatched','queued')",
                (json.dumps(payload, ensure_ascii=False), result, seq))
            if c.rowcount != 1:
                db.rollback()
                return {}
            db.commit()
            return qinfo
        except Exception as e:
            log.warning(f"defer_event_capacity_busy failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception as _swallow_e:
                log.warning(f"defer_event_capacity_busy: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.defer_event_capacity_busy")
            return {}

_STALE_RUNNING_SECONDS_DEFAULT = 7200

_STALE_RUNNING_SECONDS_MIN = 300

_STALE_RUNNING_SCAN_LIMIT = 200

_STALE_RUNNING_SCAN_PAGES = 5

_STALE_RUNNING_AUDIT_WINDOW_SECONDS = int(
    (os.environ.get("GRAPE_STALE_RUNNING_AUDIT_WINDOW_SECONDS") or "600").strip() or 600)

_STALE_RUNNING_LOOKBACK_SECONDS = int(
    (os.environ.get("GRAPE_STALE_RUNNING_LOOKBACK_SECONDS") or "604800").strip() or 604800)

def stale_running_threshold_seconds() -> int:
    raw = (os.environ.get("GRAPE_STALE_RUNNING_SECONDS") or "").strip()
    value = _STALE_RUNNING_SECONDS_DEFAULT
    if raw:
        try:
            value = int(float(raw))
        except (TypeError, ValueError) as e:
            log.debug(f"GRAPE_STALE_RUNNING_SECONDS={raw!r} invalid, "
                      f"fallback default {_STALE_RUNNING_SECONDS_DEFAULT}s: {e}")
    return max(value, _STALE_RUNNING_SECONDS_MIN)

def _overlap_marker(agent_type, seqs) -> str:
    return (f"agent={agent_type or ''} count={len(seqs)} "
            f"seqs=[{','.join(str(int(s)) for s in seqs)}]")

def _stale_marker(seq, agent_type) -> str:
    return f"seq=[{int(seq)}] agent={agent_type or ''}"

def _audit_seen(repo_key, issue_id, event_type, reason, marker, cutoff) -> bool:
    try:
        with db_lock:
            _c = db.cursor()
            _c.execute(
                "SELECT COUNT(*) FROM event_skipped WHERE repo_key=? AND issue_id=? "
                "AND event_type=? AND reason=? AND detail LIKE ? AND created_at >= ?",
                (repo_key, issue_id or "", event_type, reason, f"%{marker}%", cutoff))
            _seen = _c.fetchone()
        return bool(_seen and int(_seen[0] or 0) > 0)
    except Exception as e:
        log.warning(f"event audit dedup query failed ({event_type}/{marker}): {e}")
        return False

def _age_seconds_from_iso(value) -> int:
    from datetime import timezone as _timezone
    try:
        _dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return 0
    if _dt.tzinfo is None:
        _dt = _dt.replace(tzinfo=_timezone.utc)
    return max(int(time.time() - _dt.timestamp()), 0)

def _stale_candidate_page(stale_cut, lookback, page_size, after=None) -> list | None:
    _tl = SYSTEM_TRACE_EVENT_TYPES
    _tl_ph = ",".join("?" * len(_tl))
    rows = []
    try:
        with db_lock:
            c = db.cursor()
            if after is None:
                c.execute(
                    "SELECT seq, repo_key, issue_id, agent_type, started_at FROM events "
                    "WHERE status='running' AND started_at IS NOT NULL AND started_at != '' "
                    "AND started_at < ? AND created_at >= ? "
                    "AND event_type NOT IN (" + _tl_ph + ") "
                    "ORDER BY started_at, seq LIMIT ?",
                    (stale_cut, lookback, *_tl, page_size))
            else:
                c.execute(
                    "SELECT seq, repo_key, issue_id, agent_type, started_at FROM events "
                    "WHERE status='running' AND started_at IS NOT NULL AND started_at != '' "
                    "AND started_at < ? AND created_at >= ? "
                    "AND (started_at > ? OR (started_at = ? AND seq > ?)) "
                    "AND event_type NOT IN (" + _tl_ph + ") "
                    "ORDER BY started_at, seq LIMIT ?",
                    (stale_cut, lookback, after[0], after[0], after[1], *_tl, page_size))
            while True:
                row = c.fetchone()
                if not row:
                    break
                rows.append(row)
    except Exception as e:
        log.warning(f"detect_stale_running_events query failed: {e}")
        return None
    return rows

def _stale_probe_active(seqs) -> set | None:
    from src.domains.runtime.engine import cleanup as _cleanup
    try:
        with _cleanup._sweep_cursor() as c:
            return _cleanup.event_seqs_with_active_tasks(c, seqs)
    except Exception as e:
        log.warning(f"detect_stale_running_events liveness query failed: {e}")
        return None

def detect_stale_running_events(
        threshold_seconds: int | None = None,
        audit_window_seconds: int | None = None,
        lookback_seconds: int | None = None,
        scan_limit: int = _STALE_RUNNING_SCAN_LIMIT) -> list:
    from datetime import datetime, timedelta, timezone

    from src.kernel.time_utils import db_now_str
    from src.domains.runtime.engine import cleanup as _cleanup

    threshold = int(threshold_seconds or stale_running_threshold_seconds())
    window = max(int(audit_window_seconds or _STALE_RUNNING_AUDIT_WINDOW_SECONDS), 1)
    cutoff = db_now_str(-window)
    lookback = db_now_str(-max(int(lookback_seconds or _STALE_RUNNING_LOOKBACK_SECONDS),
                               threshold * 2))
    stale_cut = (datetime.now(timezone.utc) - timedelta(seconds=threshold)).isoformat()
    limit = max(int(scan_limit or 0), 1)
    dead = []
    after = None
    for _page in range(_STALE_RUNNING_SCAN_PAGES):
        rows = _stale_candidate_page(stale_cut, lookback, limit, after)
        if rows is None:
            return []
        if not rows:
            break
        live = _stale_probe_active([r[0] for r in rows])
        if live is None:
            return []
        dead.extend(r for r in rows if r[0] not in live)
        if len(dead) >= limit:
            dead = dead[:limit]
            break
        if len(rows) < limit:
            break
        _last = rows[-1]
        after = (_last[4], _last[0])
    if not dead:
        return []
    try:
        _cleanup.recover_stale_running_events([int(r[0]) for r in dead])
    except Exception as e:
        log.warning(f"detect_stale_running_events recover failed: {e}")
    found = []
    for seq, repo_key, issue_id, agent_type, started_at in dead:
        if _audit_seen(repo_key, issue_id or "", "stale_running",
                       "running_stale_timeout", _stale_marker(seq, agent_type), cutoff):
            continue
        found.append({"seq": int(seq), "repo_key": repo_key,
                      "issue_id": issue_id or "", "agent_type": agent_type,
                      "elapsed_seconds": _age_seconds_from_iso(started_at),
                      "reclaimed": False})
    if not found:
        return []
    _status = {}
    try:
        with db_lock:
            _sc = db.cursor()
            _ph = ",".join("?" * len(found))
            _sc.execute(f"SELECT seq, status FROM events WHERE seq IN ({_ph})",
                        [f["seq"] for f in found])
            _status = {r[0]: str(r[1] or "") for r in _sc.fetchall()}
    except Exception as e:
        log.debug(f"detect_stale_running_events status reread failed: {e}")
    for item in found:
        item["reclaimed"] = _status.get(item["seq"], "") not in ("", "pending", "running")
        log.warning(
            "A2A_STALE_RUNNING_ALERT: repo=%s issue=%s agent=%s seq=%s elapsed=%ss "
            "(single running event past threshold with no in-flight task; reclaimed=%s)",
            item["repo_key"], item["issue_id"], item["agent_type"], item["seq"],
            item["elapsed_seconds"], item["reclaimed"])
        try:
            append_skipped_event(
                item["repo_key"], "stale_running", "running_stale_timeout",
                f"{_stale_marker(item['seq'], item['agent_type'])} "
                f"elapsed={item['elapsed_seconds']}s",
                issue_id=item["issue_id"])
        except Exception as _ae:
            log.warning(f"detect_stale_running_events audit failed: {_ae}")
    return found

ISSUE_DETAIL_VISIBLE_SKIP_REASONS = (
    "user_confirm_done",
    "user_cancel",
    "user_resume",
    "user_resume_noop",
    "user_resume_dispatch_failed",
)

def get_issue_visible_skipped(repo_key: str, issue_id: str, limit: int = 50) -> list[dict]:
    if not repo_key or not issue_id:
        return []
    reasons = ISSUE_DETAIL_VISIBLE_SKIP_REASONS
    reason_placeholders = ",".join("?" for _ in reasons)
    normalized_issue_id = str(issue_id).lstrip("#")
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT reason, event_type, detail, created_at FROM event_skipped "
            "WHERE repo_key=? AND issue_id IN (?,?) AND reason IN ("
            + reason_placeholders + ") ORDER BY id DESC LIMIT ?",
            (repo_key, str(issue_id), normalized_issue_id, *reasons, int(limit)))
        rows = c.fetchall()
    return [{"reason": r[0] or "", "event_type": r[1] or "",
             "detail": r[2] or "", "created_at": r[3] or ""} for r in rows]
