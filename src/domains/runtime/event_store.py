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
from src.kernel.runtime_swallow_metrics import record_swallowed as _record_swallowed
from src.kernel.issue_ident import (
    is_actionable_issue_number, normalize_issue_ident, owner_scope_key)
from src.kernel.pr_scope import normalize_pr_number as _normalize_pr_number
from src.kernel.time_utils import normalize_event_time, utc_now_iso
from src.kernel.event_payload_view import payload_view_from_json
from src.kernel.a2a_context import a2a_event_context_key
from src.kernel.context_digest import build_digest, render_compact
from src.kernel.task_states import TERMINAL_TASK_STATUSES
from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES
from src.domains.runtime.event_terminal import TERMINAL_EVENT_STATUSES, COMPLETED_AT_FILL
from src.domains.runtime.agents.failure_info import (
    failure_info_for_status,
    finalize_failure_info,
    failure_info_json,
    parse_failure_info,
)
from src.domains.runtime.agents.tasks_complete_check import (
    apply_missing_tasks_complete,
    annotate_result as _annotate_missing_tasks_complete,
)

_EVENTS_COLUMNS_CACHE = None

REPLAYABLE_EVENT_STATUSES = ("failed", "cancelled", "superseded")
FORCE_REPLAYABLE_STATUSES = ("completed", "failed", "cancelled", "superseded")


def is_replayable_status(status: str, *, force: bool = False) -> bool:
    statuses = FORCE_REPLAYABLE_STATUSES if force else REPLAYABLE_EVENT_STATUSES
    return str(status or "").strip() in statuses


_LIKE_ESCAPE = "|"


def escape_like_literal(value: str) -> str:
    out = []
    for ch in str(value or ""):
        if ch in (_LIKE_ESCAPE, "%", "_"):
            out.append(_LIKE_ESCAPE)
        out.append(ch)
    return "".join(out)


def canonical_engine_type(engine_name: str | None) -> str:
    name = (engine_name or "").strip().lower()
    if not name:
        return ""
    head = name.split(":", 1)[0]
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get(head)
        if d:
            return d.get("canonical") or head
    except Exception as e:
        log.debug(f"canonical_engine_type resolve failed name={name}: {e}")
    return head


def engine_type_query_names(value: str | None) -> list[str]:
    name = (value or "").strip().lower()
    if not name:
        return []
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get(name)
        if d:
            names = {d.get("canonical") or name, *(d.get("aliases") or [])}
            return sorted(n for n in names if n)
    except Exception as e:
        log.debug(f"engine_type_query_names expand failed value={name}: {e}")
    return [name]


def _events_columns(c) -> set:
    global _EVENTS_COLUMNS_CACHE
    if _EVENTS_COLUMNS_CACHE is not None:
        return _EVENTS_COLUMNS_CACHE
    from src.kernel.ddl_safety import table_columns

    cols = set(table_columns(c, "events"))
    _EVENTS_COLUMNS_CACHE = cols
    return cols


_repo_locks = {}
_repo_locks_lock = threading.Lock()


def acquire_repo_lock(repo_key: str) -> asyncio.Lock:
    with _repo_locks_lock:
        if repo_key not in _repo_locks:
            _repo_locks[repo_key] = asyncio.Lock()
        return _repo_locks[repo_key]


def _extract_issue_id_from_text(text: str) -> str:
    if not text:
        return ""
    import re
    m = re.search(r'/issues/(\d+)', text)
    if m and m.group(1) != "0":
        return f"#{m.group(1)}"
    return ""


def _extract_issue_id_from_link(text: str) -> str:
    if not text:
        return ""
    import re
    m = re.search(r'/(?:issues|pulls|merge_requests)/(\d+)', text)
    if m and m.group(1) != "0":
        return f"#{m.group(1)}"
    return ""


def _extract_entity_type_from_text(text: str) -> str:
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


_MEDIUMTEXT_MAX_BYTES = 16_777_215
_PAYLOAD_WARN_BYTES = 1_048_576


def payload_size_exceeded(payload_bytes: int) -> bool:
    return payload_bytes > _MEDIUMTEXT_MAX_BYTES


def payload_size_guard(payload_bytes: int, event_type: str, repo_key: str,
                       issue_id: str) -> bool:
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
    except Exception as e:
        log.warning(f"PR review dedupe keys register failed repo={repo_key} seq={event_seq}: {e}")


def _resolve_org_id_before_lock(repo_key: str) -> str | None:
    try:
        from src.domains.mgmt.public import get_org_id_by_repo_key
        return get_org_id_by_repo_key(repo_key)
    except Exception as e:
        log.warning(f"resolve org_id before event lock failed repo={repo_key}: {e}")
        return None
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


def _insert_event_row(c, repo_key: str, event_type: str, title: str, issue_id: str,
                      agent_type: str, source: str, actor: str, summary: str,
                      payload: dict, status: str, result: str, scene_id: str,
                      entity_type: str, idempotency_key: str,
                      completed_at: str, org_id: str, skill: str = "") -> int:
    if org_id is None:
        raise ValueError("org_id must be resolved before acquiring the runtime lock")
    _org_id = org_id
    _payload_json = json.dumps(payload or {})
    if not payload_size_guard(len(_payload_json.encode("utf-8")),
                              event_type, repo_key, issue_id):
        return 0
    _cols = ["repo_key", "issue_id", "event_type", "source", "agent_type", "title",
             "actor", "summary", "payload", "status", "result", "scene_id",
             "entity_type", "org_id"]
    _vals = [repo_key, issue_id, event_type, source, agent_type, title, actor,
             summary, _payload_json, status, result, scene_id, entity_type, _org_id]
    if idempotency_key:
        _cols.append("idempotency_key")
        _vals.append(idempotency_key)
    if _events_column_exists(c, "pr_number"):
        _cols.append("pr_number")
        _vals.append(_payload_pr_number(payload))
    _cols.extend(("completed_at", "skill"))
    _vals.extend((completed_at, skill or ""))
    c.execute(
        f"INSERT INTO events ({', '.join(_cols)}) "
        f"VALUES ({', '.join(['?'] * len(_cols))})",
        tuple(_vals))
    _seq = c.lastrowid
    c.execute("SELECT seq FROM events WHERE seq=?", (_seq,))
    if not c.fetchone():
        log.warning(f"Event store FAILED: INSERT returned lastrowid={_seq} but row not found "
                    f"(WAL conflict?), repo={repo_key}, type={event_type}")
        return 0
    _register_pr_review_dedupe_keys(c, repo_key, payload, _seq)
    if str(issue_id or "").startswith("#pr_"):
        mark_pr_subscription_dirty(c, repo_key, issue_id)
    return _seq


def _existing_seq_for_idempotency(repo_key: str, idempotency_key: str) -> int:
    if not idempotency_key:
        return 0
    _existing = find_event_by_idempotency_key(repo_key, idempotency_key)
    if _existing:
        return -int(_existing["seq"])
    return 0


def next_replay_idempotency_key(repo_key: str, base_key: str, occupied_seq: int) -> str:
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
    if not repo_key or not seq:
        return None
    try:
        with runtime_read(db) as c:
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
    if not repo_key or not seq:
        return {}
    try:
        with runtime_read(db) as c:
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
                info = failure_info_for_status(row[0], row[_idx]) or {}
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
            mark_pr_subscription_dirty_by_seq(c, seq)
            db.commit()
    except Exception as e:
        log.warning(f"mark_event_superseded prepare failed seq={seq}: {e}")
        return False
    update_event_status(seq, "superseded")
    return True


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


INFLIGHT_ISSUE_NODE_STATUSES = ("running", "dispatched", "queued")
_HANDOFF_CLOSEABLE_STATUSES = INFLIGHT_ISSUE_NODE_STATUSES + (
    "failed", "cancelled", "skipped")
_ISSUE_NODE_AGENT = "issue"


def release_event_guard_on_cursor(c, repo_key: str, issue_id: str,
                                  agent_type: str, seq: int) -> None:
    c.execute(
        "DELETE FROM event_active_guard WHERE repo_key=? AND issue_id=? "
        "AND agent_type=? AND seq=?",
        (repo_key, issue_id, agent_type, seq))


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


def close_inflight_events_for_handoff_on_cursor(
        c, repo_key: str, issue_id: str, *, target_scene_id: str = "",
        source_scene_id: str = "", target_node: str = "",
        reason: str = "", exclude_seqs=(),
        superseded_by_seq: int = 0,
        agent_type: str = _ISSUE_NODE_AGENT) -> list:
    """在调用方事务内把原场景在途节点迁到 ``superseded``，返回回滚快照。

    调用方负责 ``commit``/``rollback``：本函数抛出的异常由调用方回滚整个事务，
    满足「收口失败则移交整体回滚，不半途提交」。默认只处理 ``agent_type='issue'``
    的同阶段节点；``completed`` 不覆盖。

    场景范围：除 ``target_scene_id`` 外的全部旧场景；第三方发起的移交可能已刷新
    Issue 绑定场景，故以目标场景作为收口边界。
    收口写入 superseded_by_seq / superseded_reason / target_scene_id 留痕，同时
    释放阶段守卫，不触发排队 drain。返回每个被收口事件的原始字段快照，供派发
    失败时精确还原。
    """
    _issue = issue_id or "#0"
    _exclude = set()
    for _s in (exclude_seqs or ()):
        try:
            _exclude.add(int(_s))
        except (TypeError, ValueError):
            continue
    _target = str(target_scene_id or "").strip()
    _node = str(target_node or "").strip()
    _stage = str(agent_type or _ISSUE_NODE_AGENT).strip() or _ISSUE_NODE_AGENT
    _sup_seq = 0
    try:
        _sup_seq = int(superseded_by_seq or 0)
    except (TypeError, ValueError):
        _sup_seq = 0
    _now = utc_now_iso()
    _status_ph = ",".join("?" for _ in _HANDOFF_CLOSEABLE_STATUSES)
    c.execute(
        "SELECT seq, status, scene_id, agent_type, payload, result, completed_at "
        "FROM events "
        f"WHERE repo_key=? AND issue_id=? AND agent_type=? "
        f"AND status IN ({_status_ph}) ORDER BY seq ASC",
        (repo_key, _issue, _stage, *_HANDOFF_CLOSEABLE_STATUSES))
    snapshots: list = []
    for seq, status, scene_id, row_agent, payload_raw, result_raw, completed_at in (
            c.fetchall() or []):
        _seq = int(seq or 0)
        if _seq <= 0 or _seq in _exclude:
            continue
        _scene = str(scene_id or "").strip()
        if _target and _scene == _target:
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
            "target_scene_id": _target,
            "superseded_at": _now,
        })
        if reason:
            _payload["handed_off_reason"] = reason[:200]
            _payload["superseded_reason"] = reason[:200]
        if _sup_seq > 0:
            _payload["superseded_by_seq"] = _sup_seq
        _note = (f"[superseded] [handed_off] cross-pipeline → {_target}/{_node}"
                 + (f": {reason[:100]}" if reason else ""))
        c.execute(
            "UPDATE events SET status='superseded', payload=?, result=?, "
            f"{COMPLETED_AT_FILL} WHERE seq=?",
            (json.dumps(_payload), _note[:200], _now, _seq))
        release_event_guard_on_cursor(c, repo_key, _issue, str(agent_type or ""), _seq)
        snapshots.append({
            "seq": _seq, "repo_key": repo_key, "issue_id": _issue,
            "agent_type": str(row_agent or _stage), "status": _from_status,
            "payload": payload_raw or "{}", "result": result_raw or "",
            "completed_at": completed_at or "",
        })
    return snapshots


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


def reopen_handed_off_events(snapshots) -> list:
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
        except Exception as _swallow_e:
            log.warning(f"reopen_handed_off_events: swallowed exception: {_swallow_e}")
            _record_swallowed("event_store.reopen_handed_off_events")
        log.warning(f"reopen_handed_off_events failed: {e}")
        return []
    return restored


def _coerce_event_payload(payload) -> dict:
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
                             exclude_seqs: set | None = None,
                             agent_type: str = _ISSUE_NODE_AGENT) -> dict:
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
            if exclude_seqs and _seq in exclude_seqs:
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
    except Exception as e:
        log.warning(f"is_live_event_seq check failed repo={repo_key} seq={seq}: {e}")
        return False


def normalize_task_event_seq(repo_key: str, event_seq) -> tuple:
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
    except Exception as e:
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
    except Exception as e:
        log.warning(f"dispatch receipt sync failed seq={seq} status={status}: {e}")


def record_dispatch_receipt(seq, states, *, issue: str = "", target_node: str = "",
                            error_class: str = "", reason: str = ""):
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
    except Exception as e:
        log.warning(f"dispatch receipt record failed seq={seq} states={_states}: {e}")


def append_event(repo_key: str, event_type: str, title: str = "",
                 issue_id: str = "", agent_type: str = "", source: str = "gitcode",
                 actor: str = "", summary: str = "",
                 payload: dict = None, status: str = "completed",
                 result: str = "", scene_id: str = "",
                 entity_type: str = "", idempotency_key: str = "",
                 completed_at: str = "", on_insert=None, skill: str = "") -> int:
    if not issue_id:
        if isinstance(payload, dict):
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
                if is_actionable_issue_number(_num):
                    issue_id = f"#{normalize_issue_ident(_num)}"
        if not issue_id:
            issue_id = _extract_issue_id_from_link(result) or _extract_issue_id_from_link(summary) \
                or _extract_issue_id_from_link(title)
    if event_type in ("a2a_event", "cross_scene_handoff"):
        from src.domains.runtime.a2a_event_identity import annotate_a2a_identity
        payload = annotate_a2a_identity(payload, agent_type, repo_key=repo_key)
    if (event_type == "a2a_event" and isinstance(payload, dict)
            and str(payload.get("context") or "").strip()
            and not str(payload.get("context_generated_at") or "").strip()):
        from datetime import datetime, timezone as _tz_5108
        payload["context_generated_at"] = datetime.now(_tz_5108.utc).isoformat()
    _seq = 0
    if status in ("completed", "failed", "cancelled", "timeout") and not completed_at:
        completed_at = utc_now_iso()
    _org_id_pre = _resolve_org_id_before_lock(repo_key)
    if _org_id_pre is None:
        return 0
    _org_id = str(_org_id_pre)

    with db_lock:
        _replay_round = 0
        while True:
            c = db.cursor()
            try:
                _seq = _insert_event_row(
                    c, repo_key, event_type, title, issue_id, agent_type, source, actor,
                    summary, payload, status, result, scene_id, entity_type,
                    idempotency_key, completed_at, org_id=_org_id,
                    skill=skill)

                if _seq:
                    if (event_type in ("a2a_event", "cross_scene_handoff")
                            and isinstance(payload, dict)):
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
                idempotency_key, _replay_round, _retried = _retry_replay_key(
                    repo_key, idempotency_key, payload, _replay_round)
                if _retried:
                    db.rollback()
                    continue
                db.rollback()
                return _existing_seq_for_idempotency(repo_key, idempotency_key)
            except Exception as e:
                log.warning(f"Failed to store event: {e}")
                try:
                    db.rollback()
                except Exception as _swallow_e:
                    log.warning(f"append_event: swallowed exception: {_swallow_e}")
                    _record_swallowed("event_store.append_event")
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
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception:
        pass
    return _seq


def append_queued_a2a_event(repo_key: str, *, issue_id: str, agent_type: str,
                            title: str, summary: str, payload: dict,
                            context_key: str, idempotency_key: str = "",
                            skill: str = "") -> int:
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
    _org_id = str(_org_id_pre)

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
                    org_id=_org_id, skill=skill)

                if _seq:
                    from src.domains.runtime.pipeline.dispatch_closure import (
                        RECEIPT_ACCEPTED)
                    _apply_dispatch_receipt(
                        _payload, RECEIPT_ACCEPTED, issue=issue_id,
                        target_node=agent_type, event_seq=_seq)
                    c.execute("UPDATE events SET payload=? WHERE seq=?",
                              (json.dumps(_payload, ensure_ascii=False), _seq))
                    db.commit()
                    return _seq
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
                try:
                    db.rollback()
                except Exception as _swallow_e:
                    log.warning(f"append_queued_a2a_event: swallowed exception: {_swallow_e}")
                    _record_swallowed("event_store.append_queued_a2a_event")
                idempotency_key, _replay_round, _retried = _retry_replay_key(
                    repo_key, idempotency_key, _payload, _replay_round)
                if _retried:
                    continue
                _existing = _existing_seq_for_idempotency(repo_key, idempotency_key)
                if _existing:
                    return _existing
                return 0


A2A_QUEUE_REASON_ENGINE_UNREACHABLE = "engine_unreachable"
A2A_QUEUE_TTL_DEFAULT_SECONDS = 86400
A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS = 30


def a2a_queue_ttl_seconds() -> int:
    try:
        return max(60, int(_env_int("GRAPE_A2A_QUEUE_TTL_SECONDS",
                                    A2A_QUEUE_TTL_DEFAULT_SECONDS)))
    except Exception:
        return A2A_QUEUE_TTL_DEFAULT_SECONDS


def a2a_queue_retry_backoff_seconds() -> int:
    try:
        return max(1, int(_env_int("GRAPE_A2A_QUEUE_RETRY_BACKOFF_SECONDS",
                                   A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS)))
    except Exception:
        return A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS


def _a2a_queue_iso_after(seconds: float) -> str:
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
    from datetime import datetime, timezone as _tz
    if not isinstance(qinfo, dict):
        return False
    exp = _a2a_queue_parse_iso(qinfo.get("expires_at"))
    return bool(exp and exp <= datetime.now(_tz.utc))


def a2a_queue_retry_due(qinfo: dict) -> bool:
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
            if not row or str(row[4] or "") not in ("pending", "running", "dispatched"):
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
                "WHERE seq=? AND status IN ('pending','running','dispatched')",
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
            except Exception as _swallow_e:
                log.warning(f"requeue_a2a_event_engine_unreachable: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.requeue_a2a_event_engine_unreachable")
            return {}
    try:
        from src.domains.runtime.event_store import claim_event_guard, update_event_guard_seq
        claim_event_guard(_repo_key, _issue_id or "#0", _agent_type)
        update_event_guard_seq(_repo_key, _issue_id or "#0", _agent_type, seq)
    except Exception as e:
        log.debug(f"A2A #5418: re-claim guard failed seq={seq}: {e}")
    return {"queued": True, "queue_seq": seq, "seq": seq,
            "reason": reason, "expires_at": expires_at,
            "dedup_key": _dedup_key, "ttl_seconds": ttl}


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


def mark_a2a_queue_delivered(seq: int) -> bool:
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
            except Exception as _swallow_e:
                log.warning(f"mark_a2a_queue_delivered: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.mark_a2a_queue_delivered")
            return False


def mark_a2a_queue_retry(seq: int, *, reason: str = "",
                         backoff_seconds: int | None = None) -> dict:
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
            except Exception as _swallow_e:
                log.warning(f"mark_a2a_queue_retry: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.mark_a2a_queue_retry")
            return {}


def mark_a2a_queue_expired(seq: int, reason: str = "") -> bool:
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
            except Exception as _swallow_e:
                log.warning(f"mark_a2a_queue_expired: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.mark_a2a_queue_expired")
            return False


A2A_QUEUE_REASON_ENGINE_UNREACHABLE = "engine_unreachable"
A2A_QUEUE_TTL_DEFAULT_SECONDS = 86400
A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS = 30


def find_event_by_idempotency_key(repo_key: str, idempotency_key: str) -> dict | None:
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


_A2A_REJECTED_EVENT_STATUSES = tuple(sorted(
    (set(TERMINAL_TASK_STATUSES) - {"completed"}) | {"timeout", "skipped"}))


def find_accepted_a2a_repo_key(repo_keys) -> str:
    keys = [str(k) for k in (repo_keys or []) if str(k)]
    if not keys:
        return ""
    ph = ",".join(["?"] * len(keys))
    rejected = ",".join(["?"] * len(_A2A_REJECTED_EVENT_STATUSES))
    try:
        with runtime_read(db) as c:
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
                           window_seconds: int = 60) -> int:
    from src.kernel.time_utils import db_now_str
    from src.kernel.event_scope import GENERIC_DEDUP_EXEMPT_EVENT_TYPES
    cutoff = db_now_str(-window_seconds)
    exempt = tuple(sorted(GENERIC_DEDUP_EXEMPT_EVENT_TYPES))
    with runtime_read(db) as c:
        c.execute(
            "SELECT seq FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
            f"AND event_type NOT IN ({','.join('?' for _ in exempt)}) "
            "AND created_at >= ? ORDER BY seq DESC LIMIT 1",
            (repo_key, issue_id or "#0", agent_type, *exempt, cutoff))
        row = c.fetchone()
        return row[0] if row else 0


def claim_event_guard(repo_key: str, issue_id: str, agent_type: str) -> bool:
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
    try:
        with db_lock:
            c = db.cursor()
            release_event_guard_on_cursor(c, repo_key, issue_id, agent_type, seq)
            db.commit()
    except Exception as e:
        log.warning(f"release_event_guard failed seq={seq}: {e}")


_GUARD_TERMINAL_EVENT_STATUSES = frozenset(
    {*TERMINAL_EVENT_STATUSES, "timeout_failed", "skipped"})
_GUARD_MISSING_EVENT = "__missing__"
_STAGE_GUARD_STALE_SECONDS = 1800


def stage_dispatch_key(repo_key: str, issue_id: str, agent_type: str) -> str:
    return f"issue-stage:{repo_key}:{issue_id or '#0'}:{agent_type or ''}"


def make_stage_guard_holder(repo_key: str, issue_id: str, agent_type: str, *,
                            seq: int = 0, created_at: str = "",
                            event_type: str = "", status: str = "") -> dict:
    iid = issue_id or "#0"
    return {"seq": int(seq or 0), "created_at": created_at or "",
            "agent": agent_type, "event_type": event_type or "",
            "status": status or "",
            "stage_key": stage_dispatch_key(repo_key, iid, agent_type)}


def get_event_guard_holder(repo_key: str, issue_id: str, agent_type: str) -> dict:
    if not (repo_key and agent_type):
        return {}
    iid = issue_id or "#0"
    try:
        with runtime_read(db) as c:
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
    except Exception as e:
        log.warning(f"get_event_guard_holder failed ({repo_key}, {issue_id}, {agent_type}): {e}")
        return {}


def claim_stage_guard_on_cursor(c, repo_key: str, issue_id: str, agent_type: str,
                                allow_seq: int = 0, now: str = "") -> tuple:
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
        c.execute(
            "INSERT OR IGNORE INTO event_active_guard "
            "(repo_key, issue_id, agent_type, seq, created_at) VALUES (?,?,?,0,?)",
            (repo_key, iid, agent_type, _now))
        return (c.rowcount == 1), {}
    hseq = int(row[0] or 0)
    if hseq == 0 and row[1] and str(row[1]) < _utc_now_str(-_STAGE_GUARD_STALE_SECONDS):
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
    except Exception as e:
        log.warning(f"claim_stage_guard failed ({repo_key}, {issue_id}, {agent_type}): {e}")
        return True, {}


import os as _overlap_env_mod
_OVERLAP_AUDIT_WINDOW_SECONDS = int(
    (os.environ.get("GRAPE_OVERLAP_AUDIT_WINDOW_SECONDS") or "600").strip() or 600)
_OVERLAP_LOOKBACK_SECONDS = int(
    (os.environ.get("GRAPE_OVERLAP_LOOKBACK_SECONDS") or "604800").strip() or 604800)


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


def detect_concurrent_running_overlaps(
        audit_window_seconds: int = _OVERLAP_AUDIT_WINDOW_SECONDS,
        lookback_seconds: int = _OVERLAP_LOOKBACK_SECONDS) -> list:
    from src.kernel.time_utils import db_now_str
    found = []
    window = max(int(audit_window_seconds or 0), 1)
    cutoff = db_now_str(-window)
    lookback = db_now_str(-max(int(lookback_seconds or 0), window))
    _tl = tuple(SYSTEM_TRACE_EVENT_TYPES)
    _tl_ph = ",".join("?" * len(_tl))
    groups = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT repo_key, issue_id, agent_type FROM events "
                "WHERE status IN ('running','dispatched') AND created_at >= ? "
                "AND event_type NOT IN (" + _tl_ph + ") "
                "GROUP BY repo_key, issue_id, agent_type HAVING COUNT(*) > 1",
                (lookback, *_tl))
            _mc = db.cursor()
            while True:
                row = c.fetchone()
                if not row:
                    break
                repo_key, issue_id, agent_type = row
                _mc.execute(
                    "SELECT seq FROM events WHERE status IN ('running','dispatched') "
                    "AND created_at >= ? AND event_type NOT IN (" + _tl_ph + ") "
                    "AND repo_key=? AND COALESCE(issue_id,'')=? AND COALESCE(agent_type,'')=? "
                    "ORDER BY seq",
                    (lookback, *_tl, repo_key, issue_id or "", agent_type or ""))
                seqs = []
                while True:
                    _r = _mc.fetchone()
                    if not _r:
                        break
                    seqs.append(int(_r[0]))
                if len(seqs) < 2:
                    continue
                groups.append((repo_key, issue_id or "", agent_type, seqs))
    except Exception as e:
        log.warning(f"detect_concurrent_running_overlaps query failed: {e}")
        return found
    for repo_key, issue_id, agent_type, seqs in groups:
        if _audit_seen(repo_key, issue_id, "dispatch_overlap",
                       "concurrent_running_overlap", _overlap_marker(agent_type, seqs), cutoff):
            continue
        found.append({"repo_key": repo_key, "issue_id": issue_id,
                      "agent_type": agent_type, "count": len(seqs),
                      "seqs": seqs, "first_seq": seqs[0], "last_seq": seqs[-1]})
    for item in found:
        detail = _overlap_marker(item["agent_type"], item["seqs"])
        log.warning(
            "A2A_CONCURRENT_RUNNING_ALERT: repo=%s issue=%s agent=%s count=%s "
            "seqs=%s (same issue+stage has overlapping running events)",
            item["repo_key"], item["issue_id"], item["agent_type"],
            item["count"], item["seqs"])
        try:
            append_skipped_event(item["repo_key"], "dispatch_overlap",
                                 "concurrent_running_overlap", detail,
                                 issue_id=item["issue_id"])
        except Exception as _ae:
            log.warning(f"detect_concurrent_running_overlaps audit failed: {_ae}")
    return found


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


_PURGE_BATCH = 200
_PURGE_MAX_ROUNDS = 50
_LOCK_RETRY_BACKOFF_SECONDS = 0.2
_RETRYABLE_LOCK_ERROR_CODES = (1205, 1213)
_PURGE_LOCK_WAIT_SECONDS = 3

_PURGE_METRIC = None


def _is_retryable_lock_error(e: BaseException) -> bool:
    args = getattr(e, "args", None)
    if args and isinstance(args[0], int) and args[0] in _RETRYABLE_LOCK_ERROR_CODES:
        return True
    text = str(e).lower()
    return "lock wait timeout" in text or "deadlock" in text


def _purge_metric_inc(result: str, amount: int = 1) -> None:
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
    except Exception as e:
        log.debug(f"event guard purge metric skipped: {e}")


@_contextmanager
def bounded_lock_wait(c, seconds: int = _PURGE_LOCK_WAIT_SECONDS,
                      rollback_on_restore_failure: bool = False):
    from src.kernel.session_manager import _is_mysql_backend

    if not _is_mysql_backend():
        yield
        return
    prev = None
    try:
        prev = c.execute("SELECT @@SESSION.innodb_lock_wait_timeout").fetchone()
        prev = int(prev[0]) if prev and prev[0] is not None else None
    except Exception as e:
        log.debug(f"read innodb_lock_wait_timeout failed: {e}")
    try:
        c.execute("SET SESSION innodb_lock_wait_timeout=%d" % int(seconds))
    except Exception as e:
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
            except Exception as e:
                if attempt == 1:
                    if rollback_on_restore_failure:
                        try:
                            db.rollback()
                        except Exception as rb:
                            log.debug(f"rollback before restore retry failed: {rb}")
                    continue
                log.warning(
                    f"restore innodb_lock_wait_timeout={restore_to} failed, this connection "
                    f"keeps the bounded wait until reconnect: {e}")


def _delete_guard_batch(cutoff: str, seqs: list) -> int:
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
                deleted = int(c.rowcount or 0)
            db.commit()
            return deleted
        except Exception:
            db.rollback()
            raise


def purge_stale_event_guards(max_age_seconds: int = 1800) -> int:
    total = 0
    cutoff = _utc_now_str(-max_age_seconds)
    last_seq = -1
    for round_no in range(1, _PURGE_MAX_ROUNDS + 1):
        try:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "SELECT seq FROM event_active_guard WHERE created_at < ? AND seq > ? "
                    f"ORDER BY seq LIMIT {_PURGE_BATCH}",
                    (cutoff, last_seq))
                rows = c.fetchall()
                try:
                    db.commit()
                except Exception as e:
                    log.debug(f"purge candidate snapshot commit failed: {e}")
        except Exception as e:
            log.warning(f"purge_stale_event_guards select failed (round {round_no}): {e}")
            _purge_metric_inc("failed")
            return total
        if not rows:
            break
        seqs = [r[0] for r in rows]
        last_seq = max(seqs)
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
            _purge_metric_inc("ok", deleted)
        if len(seqs) < _PURGE_BATCH:
            break
    if total:
        log.info(f"purge_stale_event_guards purged={total}")
    return total


def _utc_now_str(offset_seconds: int = 0) -> str:
    from datetime import datetime, timezone, timedelta
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%d %H:%M:%S")


def append_terminal_suppressed_event(repo_key: str, *, event_type: str, title: str,
                                     issue_id: str, source: str, actor: str, summary: str,
                                     payload: dict, scene_id: str = "",
                                     entity_type: str = "", comment_id: str = "",
                                     reason: str = "terminal_delivery_suppressed") -> int:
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
    with db_lock:
        try:
            c = db.cursor()
            c.execute("INSERT INTO event_skipped (repo_key, issue_id, event_type, reason, detail) VALUES (?,?,?,?,?)",
                      (repo_key, issue_id or "", event_type, reason, detail))
            db.commit()
            log.info(f"Event skipped: repo={repo_key}, issue={issue_id or ''}, type={event_type}, reason={reason}, detail={detail[:80]}")
        except Exception as e:
            log.warning(f"Event skipped FAILED: {e}")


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


def merge_event_payload(seq: int, extra: dict) -> bool:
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
            if _events_column_exists(c, "pr_number"):
                c.execute("UPDATE events SET payload=?, pr_number=? WHERE seq=?",
                          (json.dumps(current, ensure_ascii=False),
                           _payload_pr_number(current), int(seq)))
            else:
                c.execute("UPDATE events SET payload=? WHERE seq=?",
                          (json.dumps(current, ensure_ascii=False), int(seq)))
            mark_pr_subscription_dirty_by_seq(c, seq)
            db.commit()
            return True
        except Exception as e:
            log.warning(f"merge_event_payload failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception as _swallow_e:
                log.warning(f"merge_event_payload: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.merge_event_payload")
            return False


def merge_event_failure_info(seq: int, extra: dict) -> bool:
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
            mark_pr_subscription_dirty_by_seq(c, seq)
            db.commit()
            return True
        except Exception as e:
            log.warning(f"merge_event_failure_info failed seq={seq}: {e}")
            try:
                db.rollback()
            except Exception as _swallow_e:
                log.warning(f"merge_event_failure_info: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.merge_event_failure_info")
            return False


def build_workspace_identity_payload(identity: dict) -> dict:
    if not isinstance(identity, dict) or not identity:
        return {}
    payload = {"workspace_identity": dict(identity)}
    for key in ("head_sha", "submodule_status"):
        val = identity.get(key)
        if val is not None:
            payload[key] = str(val)
    return payload


def merge_workspace_identity(event_seq, identity: dict) -> bool:
    payload = build_workspace_identity_payload(identity)
    if not event_seq or not payload:
        return False
    return bool(merge_event_payload(int(event_seq), payload))


COMMENT_DEDUP_DEFAULT_WINDOW_SECONDS = 1.0
def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning(f"invalid {name} {raw!r}, fallback to {default}")
        return default


COMMENT_DEDUP_SCAN_LIMIT = _env_int("GRAPE_COMMENT_DEDUP_SCAN_LIMIT", 200)
DUPLICATE_COMMENT_CONTENT_REASON = "duplicate_comment_content"
CONTENT_KEY_DIGEST_CHARS = 16


def comment_dedup_window_seconds() -> float:
    import os as _os
    raw = _os.environ.get("GRAPE_COMMENT_DEDUP_WINDOW_SECONDS", "")
    if raw not in (None, ""):
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError) as e:
            log.debug(f"comment dedup window parse failed ({raw!r}): {e}")
    return COMMENT_DEDUP_DEFAULT_WINDOW_SECONDS


def comment_dedup_now() -> float:
    import time as _time
    return _time.time()


def comment_content_fingerprint(note: str) -> str:
    import hashlib as _hashlib
    text = str(note or "").strip()
    return _hashlib.sha1(text.encode("utf-8")).hexdigest()[:CONTENT_KEY_DIGEST_CHARS]


def _comment_dedup_meta(payload) -> dict:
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
    if not repo_key or not issue_id or not content_hash:
        return {}
    window = comment_dedup_window_seconds() if window_seconds is None else float(window_seconds)
    if window <= 0:
        return {}
    now = comment_dedup_now()
    try:
        with runtime_read(db) as c:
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
    _org_id = str(_org_id_pre)

    with db_lock:
        try:
            c = db.cursor()
            _seq = _insert_event_row(
                c, repo_key, event_type, title, issue_id, agent_type, source, actor,
                evidence, payload, "skipped", DUPLICATE_COMMENT_CONTENT_REASON, scene_id,
                entity_type, "", "", org_id=_org_id)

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
    err = dict(error or {})
    code = str(err.get("error_code") or "")
    attempted = [str(k) for k in (err.get("attempted_keys") or []) if str(k)]
    resolved_key = str(err.get("repo_key") or "")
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
        idempotency_key="")


def _non_replayable_task_statuses() -> tuple:
    from src.domains.runtime.engine.service import TASK_TERMINAL_STATUSES
    return tuple(s for s in TASK_TERMINAL_STATUSES
                 if s not in ("failed", "timeout_failed", "blocked"))


CONTENT_CONTEXT_MAX_CHARS = 400


def _content_key(payload: dict) -> str:
    import hashlib as _hashlib
    if not isinstance(payload, dict):
        return ""
    raw = (f"{str(payload.get('context') or '')[:CONTENT_CONTEXT_MAX_CHARS]}"
           f"|{str(payload.get('pr_number') or '')}")
    return _hashlib.sha1(raw.encode()).hexdigest()[:CONTENT_KEY_DIGEST_CHARS]


def _completed_within(completed_at: str, window_s: int) -> bool:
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
            _task_now = str((_task_row[0] if _task_row else "") or "")
            _replayable_now = (
                str(_status) not in REPLAY_BLOCKING_EVENT_STATUSES
                and (not _task_now or _task_now not in _non_replayable_task_statuses()))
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
    if not final_text:
        return None
    import re as _re, json as _json

    _clean = final_text.replace("```json", "").replace("```", "")

    m = _re.search(r'\{\s*"actions"', _clean)
    if m:
        raw = _clean[m.start():]
        for marker in ('[PREMATURE_END_TURN]', '\n---', '\n\n['):
            idx = raw.rfind(marker)
            if idx > 0:
                raw = raw[:idx]
    else:
        m2 = _re.search(r"\{.*\}", _clean, _re.S)
        if not m2:
            return None
        raw = m2.group(0)

    for field in _KNOWN_OUTPUT_FIELDS:
        for i in range(1, len(field)):
            broken = field[:i] + '\n' + field[i:]
            if broken in raw:
                raw = raw.replace(broken, field)

    raw = _fix_json_newlines(raw)

    raw = _ensure_json_closed(raw)

    try:
        obj = _json.loads(raw)
        if _is_valid_output(obj):
            return obj
    except Exception:
        pass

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
    if not isinstance(t, dict):
        return ""
    inp = t.get("input", {})
    if isinstance(inp, dict):
        return str(inp.get("command", ""))
    if isinstance(inp, str):
        return inp
    return str(inp)


def evaluate_agent_output(agent_type: str, tool_uses: list, final_text: str) -> tuple:
    out = parse_agent_output_json(final_text)
    if out:
        conclusion = out.get("conclusion", "")
        if conclusion:
            return True, conclusion

    text = final_text or ""
    has_output = False
    result = ""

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
    m = re.search(r'PR\s*#\s*(\d+)', text)
    if m:
        result = f"创建/涉及了 PR #{m.group(1)}"
        has_output = True
        return has_output, result

    if agent_type == "coding":
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            if "POST" in cmd.upper() and ("pulls" in cmd or "merge_requests" in cmd):
                result = "提交了代码变更（PR）"
                has_output = True
                break
    elif agent_type == "issue":
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            upper = cmd.upper()
            if "POST" in upper and ("/comments" in cmd or "labels" in cmd):
                result = "对 Issue 执行了写操作（评论/标签）"
                has_output = True
                break
        if not has_output:
            if re.search(r'(评论已|已回复|已处理|invalid|标记|关闭|打标签|已创建|审查结论|分类为|已发布|已完成)', text):
                result = text.strip()[:200]
                has_output = True
            elif text.strip() and len(text.strip()) > 50 and re.search(r'(#\d+|issue|Issue|标题)', text):
                result = text.strip()[:200]
                has_output = True
    elif agent_type in ("qa", "pr"):
        for t in tool_uses:
            cmd = _extract_tool_command(t)
            if "POST" in cmd.upper() and ("comments" in cmd or "pulls" in cmd or "issues" in cmd):
                result = "发布了审查评论"
                has_output = True
                break
        if not has_output:
            if re.search(r'(审查通过|审查结论|审查完成|需.+修改|发现问题|代码审查|评论已发布|检查项|审查报告)', text):
                result = "输出了审查结论"
                has_output = True
            elif text.strip() and len(text.strip()) > 50:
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
    return {"completed": "已完成", "failed": "失败", "cancelled": "已终止"}.get(status, status)


def mark_issue_failed_after_event(repo_key: str, issue_id: str, seq: int,
                                  agent_type: str = "") -> None:
    try:
        from src.domains.runtime.pipeline_failure_notify import record_terminal_receipt
        record_terminal_receipt(repo_key, issue_id, agent_type, seq, kind="failed")
    except Exception as e:
        log.warning(f"Pipeline failed receipt failed seq={seq}: {e}")
    try:
        from src.domains.runtime.issues_center import mark_issue_failed_if_no_active_nodes
        mark_issue_failed_if_no_active_nodes(repo_key, issue_id, int(seq or 0))
    except Exception as e:
        log.warning(f"Pipeline issue failed writeback failed seq={seq}: {e}")


def resume_issue_after_completed_event(repo_key: str, issue_id: str, seq: int,
                                       agent_type: str = "") -> None:
    from src.domains.runtime.issues_center import (
        resume_issue_from_failed_on_latest_event)
    resume_issue_from_failed_on_latest_event(repo_key, issue_id, seq, agent_type)


_mark_issue_failed_after_event = mark_issue_failed_after_event


def _notify_pipeline_failure(repo_key: str, issue_id: str, agent_type: str, seq: int) -> None:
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
    _tid = str(task_id or "").strip()
    if not _tid and seq:
        try:
            row = c.execute(
                "SELECT id FROM agent_tasks WHERE event_seq=? LIMIT 1", (seq,)).fetchone()
            _tid = str(row[0] or "") if row else ""
        except Exception as e:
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
        except Exception as e:
            log.debug(f"completion check task_messages read failed task={_tid}: {e}")
    legacy_items = []
    try:
        row = c.execute("SELECT agent_logs FROM events WHERE seq=?", (seq,)).fetchone()
        legacy_items = _agent_logs_from_legacy_items(row[0] if row else None)
    except Exception as e:
        log.debug(f"completion check agent_logs read failed seq={seq}: {e}")
    sub_items = list(agent_logs) if agent_logs else []
    try:
        rows = c.execute(
            f"SELECT idx, type, ts, data, truncated FROM {EVENT_AGENT_LOGS_TABLE} "
            "WHERE event_seq=? ORDER BY idx", (seq,)).fetchall()
        sub_items.extend(_agent_log_row_item(r) for r in rows)
    except Exception as e:
        log.debug(f"completion check agent_event_logs read failed seq={seq}: {e}")
    return _merge_completion_logs(legacy_items, sub_items)


def _merge_completion_logs(legacy_items: list, sub_items: list) -> list:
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
    _TERMINAL = (*TERMINAL_EVENT_STATUSES, "superseded")
    _FALLBACK_REASON = "[E-FAIL-NODIAG] 事件置 failed 但未携带诊断信息（update_event_status 裸调用，见 #476）"
    from datetime import datetime, timezone as _tz
    _notify_repo = _notify_issue = _notify_agent = ""
    with db_lock, event_lock(seq):
        try:
            c = db.cursor()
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
                _check_exit = exit_code if exit_code is not None else (cur[1] if cur else None)
                _completed = (cur[2] if cur and cur[2] else
                              datetime.now(_tz.utc).isoformat())
                _agent_type = (cur[3] or "") if cur else ""
                _repo_key = (cur[4] or "") if cur else ""
                _issue_id = (cur[5] or "") if cur else ""
                _runtime = (cur[6] or "") if cur else ""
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
                if status == "skipped":
                    _now = datetime.now(_tz.utc).isoformat()
                    c.execute(
                        "UPDATE events SET status=?, result=?, "
                        f"exit_code=COALESCE(?, exit_code, 0), {COMPLETED_AT_FILL} WHERE seq=?",
                        (status, result or "", exit_code, _now, seq))
                elif status in _TERMINAL:
                    _now = datetime.now(_tz.utc).isoformat()
                    c.execute(
                        f"UPDATE events SET status=?, {COMPLETED_AT_FILL} WHERE seq=?",
                        (status, _now, seq))
                else:
                    c.execute("UPDATE events SET status=? WHERE seq=?", (status, seq))
                _sync_dispatch_receipt_cursor(
                    c, seq, status, result=result, failure_info=failure_info)
            mark_pr_subscription_dirty_by_seq(c, seq)
            db.commit()
        except Exception as e:
            log.warning(f"Failed to update event {seq}: {e}")
    if status == "failed" and _notify_repo:
        mark_issue_failed_after_event(_notify_repo, _notify_issue, seq, _notify_agent)
        _notify_pipeline_failure(_notify_repo, _notify_issue, _notify_agent, seq)
    if status in _TERMINAL:
        _release_guard_by_seq(seq)
        _drain_a2a_queue_after_terminal(seq)


_DRAIN_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="a2a-drain")


def _submit_deferred_drain(seq: int) -> None:
    try:
        _DRAIN_EXECUTOR.submit(_drain_deferred, seq)
    except Exception as e:
        log.warning(f"A2A queue drain deferred submit failed seq={seq}: {e}")


def _drain_deferred(seq: int) -> None:
    try:
        from src.domains.runtime.pipeline.event_pipeline import drain_queued_a2a
        drain_queued_a2a(seq)
    except Exception as e:
        log.warning(f"A2A queue drain deferred failed seq={seq}: {e}")


def _drain_a2a_queue_after_terminal(seq: int) -> None:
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
    with db_lock:
        with event_lock(seq):
            try:
                c = db.cursor()
                c.execute(
                    "UPDATE events SET status='running', exit_code=NULL, completed_at='', "
                    "structured_output=NULL, result='' WHERE seq=?",
                    (seq,))
                mark_pr_subscription_dirty_by_seq(c, seq)
                db.commit()
            except Exception as e:
                log.warning(f"reset_event_terminal failed seq={seq}: {e}")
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
    with db_lock:
        try:
            c = db.cursor()
            c.execute("UPDATE events SET issue_id=? WHERE seq=?", (issue_id, seq))
            mark_pr_subscription_dirty_by_seq(c, seq)
            db.commit()
        except Exception as e:
            log.warning(f"Failed to update event issue_id {seq}: {e}")


def update_event_config(seq: int, runtime: str, skill: str, started_at: str):
    with db_lock:
        try:
            c = db.cursor()
            c.execute("UPDATE events SET runtime=?, skill=?, started_at=? WHERE seq=?",
                      (runtime, skill, started_at, seq))
            db.commit()
        except Exception as e:
            log.warning(f"Failed to update event config {seq}: {e}")


def _mysql_backend() -> bool:
    try:
        from src.kernel.session_manager import _is_mysql_backend
        return _is_mysql_backend()
    except Exception:
        return False


def _write_guard():
    if _mysql_backend():
        from contextlib import nullcontext
        return nullcontext()
    return db_lock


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
    with _pending_payload_guard:
        return len(_pending_payload)


def _write_event_payload_fields(seq: int, agent_logs, structured_output) -> bool:
    _write_logs = bool(agent_logs)
    _logs_json = None
    if _write_logs:
        try:
            _logs_json = json.dumps(agent_logs, ensure_ascii=False)
        except Exception as e:
            log.warning(f"Event {seq}: serialize agent_logs failed: {e}")
            return False
    _structured_json = None
    if structured_output is not None:
        try:
            _structured_json = json.dumps(structured_output, ensure_ascii=False)
        except Exception as e:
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
    except Exception as e:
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
    if not completed_at:
        from datetime import datetime, timezone as _tz
        completed_at = datetime.now(_tz.utc).isoformat()
    _is_terminal = status in ("completed", "failed", "cancelled")
    _agent_type = _repo_key = _issue_id = _runtime = ""
    _terminal_written = False
    _owner_label = f"complete:{task_id or seq}"
    # Issue #6859：QA 实审 head 的平台锚点回写放在锁外执行，避免嵌套事务提前提交事件写。
    _anchor_writeback = None
    with lock_owner(_owner_label):
        with _write_guard():
            with event_lock(seq):
                with (task_lock(task_id) if task_id else _nullcontext()):
                    try:
                        c = db.cursor()
                        _has_failure_info = _events_column_exists(c, "failure_info")
                        if status == "failed":
                            _runtime_expr = ("runtime" if _events_column_exists(c, "runtime")
                                             else "''")
                            c.execute("SELECT status, agent_type, repo_key, issue_id, "
                                      + _runtime_expr + " FROM events WHERE seq=?", (seq,))
                        else:
                            c.execute("SELECT status, agent_type, repo_key, issue_id "
                                      "FROM events WHERE seq=?", (seq,))
                        row = c.fetchone()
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
                        if row and row[0] == "takeover" and status in ("completed", "failed", "cancelled"):
                            if not allow_from_takeover:
                                log.info(f"Event {seq} is taken over by a human, skip {status} overwrite")
                                return
                            log.info(f"Event {seq}: takeover -> {status} (by takeover service)")
                        if row and row[0] in ("completed", "failed", "cancelled", "superseded") and status in ("completed", "failed", "cancelled"):
                            _revive_ok = (revive_from_timeout_failed
                                          and row[0] == "failed" and status == "completed")
                            _takeover_ok = (allow_from_takeover
                                            and row[0] == "cancelled" and status in ("completed", "failed"))
                            if not (_revive_ok or _takeover_ok):
                                log.info(f"Event {seq} already {row[0]}, skip {status} overwrite (result={result[:60]})")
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
                        _result_was_empty = not (result or "").strip()
                        _raw_failure_info = parse_failure_info(failure_info)
                        if _is_terminal and not (result or "").strip():
                            _ec = exit_code if exit_code is not None else "?"
                            if isinstance(exit_code, int) and exit_code < 0:
                                from src.domains.runtime.agents.failure_info import (
                                    signal_name_for_exit, infer_term_cause)
                                _sig = signal_name_for_exit(exit_code) or "SIGKILL"
                                _cause = infer_term_cause(exit_code, "")
                                _agent_hint = str(row[1] or "") if row else ""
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
                                    _needs_correction = not _ev_started
                                    if not _needs_correction:
                                        try:
                                            from datetime import datetime as _dt_cls
                                            _ev_ep = _dt_cls.fromisoformat(
                                                normalize_event_time(_ev_started)).timestamp()
                                            _created_ep = _dt_cls.fromisoformat(
                                                normalize_event_time(_ev_created)).timestamp()
                                            _needs_correction = abs(_ev_ep - _created_ep) <= 1.0
                                            # 1.0s 容差 = 两列写入粒度的最坏差：created_at
                                            # 走 DDL 默认（秒级截断），started_at 走
                                            # datetime.now(utc).isoformat()（微秒），同一
                                            # 时刻写入的归一差值上界恰为 1s。超过即视为
                                            # 独立记录的派发/启动时刻，不再校正（Issue #7231 R3）。
                                            _needs_correction = abs(_ev_ep - _created_ep) <= 1.0  # noqa: E501
                                        except (ValueError, TypeError):
                                            _needs_correction = (_ev_started == _ev_created)
                                if _needs_correction:
                                    _started_sql = ", started_at=?"
                                    _started_param = (_task_started_at,)
                            except Exception as _se:
                                log.debug(f"Event {seq}: started_at correction skipped: {_se}")
                        if row:
                            _agent_type = str(row[1] or "")
                            _repo_key = str(row[2] or "")
                            _issue_id = str(row[3] or "")
                            _runtime = str(row[4] or "") if len(row) > 4 else ""
                        _failure_sql = ""
                        _failure_param = ()
                        if status == "failed":
                            _failure_value = finalize_failure_info(
                                failure_info, result=result, exit_code=exit_code,
                                agent=_agent_type, runtime=_runtime)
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
                            if _has_failure_info:
                                _failure_sql = ", failure_info=?"
                                _failure_param = (failure_info_json(_failure_value),)
                        elif (status == "completed" and isinstance(failure_info, dict)
                              and (failure_info.get("completion_evidence")
                                   or failure_info.get("pending_recheck")
                                   or _is_completion_write_error_category(
                                       failure_info.get("finish_reason")))):
                            if _has_failure_info:
                                _failure_sql = ", failure_info=?"
                                _failure_param = (failure_info_json(failure_info),)
                        _set_failed_node = status == "failed" and "failed_node" in cols and _agent_type
                        _failed_sql = "" if not _set_failed_node else ", failed_node=?"
                        _failed_param = () if not _set_failed_node else (_agent_type,)
                        _owner_sql = ""
                        _owner_param = ()
                        if _owner_enforced:
                            _owner_sql = " AND repo_key=? AND issue_id=?"
                            _owner_param = (row[2], row[3])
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
                            mark_pr_subscription_dirty_by_seq(c, seq)
                        db.commit()
                        if not _owner_ok:
                            log.warning(f"Event {seq}: ownership changed concurrently, "
                                        f"skip {status} write (expect repo={repo_key} "
                                        f"issue={issue_id}, Issue #6409)")
                            return
                        _terminal_written = True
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
                                        derive_completion_reviewed_head_sha as _derive_reviewed,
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
                                        mark_pr_subscription_dirty_by_seq(c, seq)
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
                        _write_payload = "structured_output" in cols
                        try:
                            _payload_ok = _write_event_payload_fields(
                                seq, agent_logs, structured_output if _write_payload else None)
                        except Exception as _pe:
                            _payload_ok = False
                            log.warning(f"Event {seq}: write payload fields raised: {_pe}")
                        if _payload_ok:
                            _payload_clear_pending(seq)
                        elif agent_logs or structured_output is not None:
                            _payload_mark_pending(seq)
                    except Exception as e:
                        log.warning(f"Failed to update event complete {seq}: {e}")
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
        except Exception:
            log.warning(f"Event {seq}: persist pr review anchor failed "
                        f"({_wrk} #{_wpr})")
    # Issue #2432：失败终态（执行失败/超时/重试耗尽）→ 异步通知飞书群，异常不阻断
    if _terminal_written and status == "failed" and _repo_key:
        mark_issue_failed_after_event(_repo_key, _issue_id, seq, _agent_type)
        _notify_pipeline_failure(_repo_key, _issue_id, _agent_type, seq)
    if _terminal_written and status == "completed" and _repo_key and _issue_id:
        resume_issue_after_completed_event(_repo_key, _issue_id, seq, _agent_type)
    if status in ("completed", "failed", "cancelled"):
        _release_guard_by_seq(seq)
        _drain_a2a_queue_after_terminal(seq)
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception:
        pass


def resolve_event_type_for_seq(seq, *, context: str = "") -> tuple[str, bool]:
    try:
        _seq = int(seq or 0)
    except (TypeError, ValueError):
        return "", False
    if not _seq:
        return "", False
    try:
        with runtime_read(db) as c:
            c.execute("SELECT event_type FROM events WHERE seq=?", (_seq,))
            row = c.fetchone()
    except Exception as e:
        log.warning(f"{context or 'event_type_for_seq'}: lookup failed seq={_seq}: {e}")
        return "", False
    value = str(row[0] or "") if row else ""
    return value, bool(value)


def event_type_for_seq(seq) -> str:
    return resolve_event_type_for_seq(seq)[0]


def get_events(repo_key: str, agent_type: str = "", issue_id: str = "",
               status: str = "", limit: int = 50, offset: int = 0,
               include_payload: bool = False, event_types=(),
               after_seq: int = 0) -> list[dict]:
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
    with runtime_read(db) as c:
        try:
            _payload_col = ", payload" if include_payload else ""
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
    from src.domains.runtime.schema_probe import column_exists
    return column_exists(c, "events", col)


def get_event_count(repo_key: str, status: str = "") -> int:
    clauses = ["repo_key=?"]
    params = [repo_key]
    if status:
        clauses.append("status=?")
        params.append(status)
    with runtime_read(db) as c:
        try:
            c.execute(f"SELECT COUNT(*) FROM events WHERE {' AND '.join(clauses)}", params)
            return c.fetchone()[0]
        except Exception:
            return 0


import os as _os_mod
_QA_VERDICT_SCAN_LIMIT = int(
    (_os_mod.environ.get("GRAPE_QA_VERDICT_SCAN_LIMIT") or "500").strip() or 500)
_QA_VERDICT_CODING_OK_STATUS = ("pending", "queued", "dispatched", "running",
                                "completed", "takeover")


def _payload_pr_number(payload: dict) -> str:
    from src.domains.runtime.migrations.events_pr_number_column import (
        event_pr_number_from_payload,
    )
    return event_pr_number_from_payload(payload)


def _normalize_issue_number(value) -> str:
    return normalize_issue_ident(value)


def _payload_issue_number(payload: dict) -> str:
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
        with runtime_read(db) as c:
            _has_structured = _events_column_exists(c, "structured_output")
            _sel_struct = "structured_output" if _has_structured else "NULL AS structured_output"
            _has_exit = _events_column_exists(c, "exit_code")
            _sel_exit = "exit_code" if _has_exit else "NULL AS exit_code"
            _has_duration = _events_column_exists(c, "duration")
            _sel_duration = "duration" if _has_duration else "NULL AS duration"
            _has_failure = _events_column_exists(c, "failure_info")
            _sel_failure = "failure_info" if _has_failure else "NULL AS failure_info"
            _has_pr = _events_column_exists(c, "pr_number")
            _cols = ("seq, status, result, summary, payload, created_at, completed_at, "
                     f"{_sel_struct}, {_sel_exit}, {_sel_duration}, {_sel_failure}, "
                     "idempotency_key")
            _from = ("FROM events WHERE repo_key=? AND agent_type='qa' "
                     "AND event_type='a2a_event' ")
            _lim = max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))
            if _has_pr:
                _sql = (f"SELECT {_cols} {_from} AND pr_number=? "
                        f"UNION ALL "
                        f"SELECT {_cols} {_from} AND COALESCE(pr_number,'')='' AND payload LIKE ? "
                        "ORDER BY seq DESC LIMIT ?")
                _params = (repo_key, _pr, repo_key, f"%{_pr}%", _lim)
            else:
                _sql = f"SELECT {_cols} {_from} AND payload LIKE ? ORDER BY seq DESC LIMIT ?"
                _params = (repo_key, f"%{_pr}%", _lim)
            c.execute(_sql, _params)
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
                "failure_info": failure_info_for_status(row[1], row[10]),
                "mustfix_unresolved": _mustfix,
                "mustfix_summary": (summarize_unresolved_required(_blob)
                                    if _mustfix else "")}
    return {}


def find_qa_events_after_seq_by_pr(repo_key: str, pr_number, after_seq: int,
                                   limit: int = _QA_VERDICT_SCAN_LIMIT) -> list:
    _pr = str(pr_number or "").strip().lstrip("#")
    try:
        _after = int(after_seq or 0)
    except (TypeError, ValueError):
        _after = 0
    if not (repo_key and _pr) or _after <= 0:
        return []
    try:
        with runtime_read(db) as c:
            _has_structured = _events_column_exists(c, "structured_output")
            _sel_struct = "structured_output" if _has_structured else "NULL AS structured_output"
            _has_exit = _events_column_exists(c, "exit_code")
            _sel_exit = "exit_code" if _has_exit else "NULL AS exit_code"
            _has_duration = _events_column_exists(c, "duration")
            _sel_duration = "duration" if _has_duration else "NULL AS duration"
            _has_failure = _events_column_exists(c, "failure_info")
            _sel_failure = "failure_info" if _has_failure else "NULL AS failure_info"
            _has_pr = _events_column_exists(c, "pr_number")
            _cols = ("seq, status, result, summary, payload, created_at, completed_at, "
                     f"{_sel_struct}, {_sel_exit}, {_sel_duration}, {_sel_failure}, "
                     "idempotency_key")
            _from = ("FROM events WHERE repo_key=? AND agent_type='qa' "
                     "AND event_type='a2a_event' AND seq>? ")
            _lim = max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))
            if _has_pr:
                _sql = (f"SELECT {_cols} {_from} AND pr_number=? "
                        f"UNION ALL "
                        f"SELECT {_cols} {_from} AND COALESCE(pr_number,'')='' AND payload LIKE ? "
                        "ORDER BY seq DESC LIMIT ?")
                _params = (repo_key, _after, _pr, repo_key, _after, f"%{_pr}%", _lim)
            else:
                _sql = (f"SELECT {_cols} {_from} AND payload LIKE ? "
                        "ORDER BY seq DESC LIMIT ?")
                _params = (repo_key, _after, f"%{_pr}%", _lim)
            c.execute(_sql, _params)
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
                    "failure_info": failure_info_for_status(row[1], row[10])})
    return out


def find_completed_qa_events_by_pr(repo_key: str, pr_number,
                                   exclude_seq: int = 0,
                                   limit: int = _QA_VERDICT_SCAN_LIMIT) -> list:
    _pr = str(pr_number or "").strip().lstrip("#")
    if not (repo_key and _pr):
        return []
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    try:
        with runtime_read(db) as c:
            _has_pr = _events_column_exists(c, "pr_number")
            _cols = "seq, payload, result, summary, completed_at, idempotency_key"
            _from = ("FROM events WHERE repo_key=? AND agent_type='qa' "
                     "AND event_type='a2a_event' AND status='completed' ")
            _lim = max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))
            if _has_pr:
                _sql = (f"SELECT {_cols} {_from} AND pr_number=? "
                        f"UNION ALL "
                        f"SELECT {_cols} {_from} AND COALESCE(pr_number,'')='' AND payload LIKE ? "
                        "ORDER BY seq DESC LIMIT ?")
                _params = (repo_key, _pr, repo_key, f"%{_pr}%", _lim)
            else:
                _sql = f"SELECT {_cols} {_from} AND payload LIKE ? ORDER BY seq DESC LIMIT ?"
                _params = (repo_key, f"%{_pr}%", _lim)
            c.execute(_sql, _params)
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
    _pr = str(pr_number or "").strip().lstrip("#")
    try:
        _vseq = int(verdict_seq or 0)
    except (TypeError, ValueError):
        _vseq = 0
    if not (repo_key and _pr and _vseq):
        return {}
    _head = str(head_sha or "").strip().lower()
    try:
        with runtime_read(db) as c:
            _has_pr = _events_column_exists(c, "pr_number")
            _cols = "seq, status, created_at, payload"
            _from = ("FROM events WHERE repo_key=? AND agent_type='coding' "
                     "AND event_type='a2a_event' ")
            _lim = max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))
            if _has_pr:
                _sql = (f"SELECT {_cols} {_from} AND pr_number=? "
                        f"UNION ALL "
                        f"SELECT {_cols} {_from} AND COALESCE(pr_number,'')='' AND payload LIKE ? "
                        "ORDER BY seq DESC LIMIT ?")
                _params = (repo_key, _pr, repo_key, f"%{_pr}%", _lim)
            else:
                _sql = f"SELECT {_cols} {_from} AND payload LIKE ? ORDER BY seq DESC LIMIT ?"
                _params = (repo_key, f"%{_pr}%", _lim)
            c.execute(_sql, _params)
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


_CODING_ACTIVE_STATUS = ("pending", "queued", "dispatched", "running")


def find_active_coding_event_by_pr(repo_key: str, pr_number,
                                   issue_number=None,
                                   exclude_seq: int = 0,
                                   limit: int = _QA_VERDICT_SCAN_LIMIT) -> dict:
    _pr = str(pr_number or "").strip().lstrip("#")
    _issue = _normalize_issue_number(issue_number)
    if not (repo_key and _pr):
        return {}
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    try:
        with runtime_read(db) as c:
            _has_pr = _events_column_exists(c, "pr_number")
            _cols = "seq, status, created_at, payload"
            _from = ("FROM events WHERE repo_key=? AND agent_type='coding' "
                     "AND event_type='a2a_event' ")
            _lim = max(1, int(limit or _QA_VERDICT_SCAN_LIMIT))
            if _has_pr:
                _sql = (f"SELECT {_cols} {_from} AND pr_number=? "
                        f"UNION ALL "
                        f"SELECT {_cols} {_from} AND COALESCE(pr_number,'')='' AND payload LIKE ? "
                        "ORDER BY seq DESC LIMIT ?")
                _params = (repo_key, _pr, repo_key, f"%{_pr}%", _lim)
            else:
                _sql = f"SELECT {_cols} {_from} AND payload LIKE ? ORDER BY seq DESC LIMIT ?"
                _params = (repo_key, f"%{_pr}%", _lim)
            c.execute(_sql, _params)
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
    _where = "repo_key=? AND issue_id != ''"
    _params: list = [repo_key]
    _where += _entity_type_where(entity_type, _params)
    with runtime_read(db) as c:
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
    try:
        from src.domains.mgmt import public as _mgmt_public

        org_id = _mgmt_public.get_repo_org_id(repo_key)
        return bool(org_id) and not _mgmt_public.get_org_is_personal(str(org_id))
    except Exception as exc:
        log.warning(f"org-scoped repo check failed repo={repo_key}: {exc}")
        return False


def get_issue_summary(repo_key: str, max_issues: int = 10, exclude_issue: str = "",
                      entity_type: str = "") -> str:
    if _is_org_scoped_repo(repo_key):
        return _get_org_issue_summary(repo_key, max_issues, exclude_issue,
                                      entity_type=entity_type)
    return _get_legacy_issue_summary(repo_key, max_issues, exclude_issue,
                                     entity_type=entity_type)


def _get_legacy_issue_summary(repo_key: str, max_issues: int = 10,
                              exclude_issue: str = "", entity_type: str = "") -> str:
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

        last_result = _get_latest_result(repo_key, iid, entity_type=entity_type)
        if last_result:
            snippet = last_result[:300].replace("\n", " ").strip()
            if len(last_result) > 300:
                snippet += "…"
            lines.append(f"    最新结论: {snippet}")

    return "Issue Pipeline:\n" + "\n".join(lines)


def _get_org_issue_summary(repo_key: str, max_issues: int = 10, exclude_issue: str = "",
                           entity_type: str = "") -> str:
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
_TERMINAL_TASK_STATUSES = TERMINAL_TASK_STATUSES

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


COMMENT_DISPATCH_IDEMPOTENT_REASON = "duplicate_comment_dispatch"
COMMENT_DISPATCH_GUARD_DEFAULT_WINDOW_SECONDS = 3600.0


def comment_dispatch_guard_window_seconds() -> float:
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
        log.warning(f"claim_comment_dispatch_guard failed ({repo_key}/{agent_type}/"
                    f"{comment_id}): {e}")
        return True


def find_comment_dispatch_guard_hit(repo_key: str, agent_type: str,
                                    comment_id: str) -> dict:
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
    hit = find_comment_dispatch_guard_hit(repo_key, agent_type, comment_id)
    if not hit:
        return {"allowed": True, "hit_seq": 0}
    hit_seq = int(hit.get("event_seq") or 0)
    if hit_seq == int(seq or 0):
        return {"allowed": True, "hit_seq": hit_seq}
    return {"allowed": False, "hit_seq": hit_seq}


def mark_comment_dispatch_skipped(seq: int, note: str) -> bool:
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


from src.kernel.runs_dedupe_metrics import dedupe_inc


def _pr_review_dedupe_hash(dedupe_key: str) -> str:
    import hashlib
    return hashlib.sha256(str(dedupe_key or "").encode("utf-8")).hexdigest()


def find_pr_review_dedupe_guard(repo_key: str, dedupe_key: str) -> dict:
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
                if _token and _token == claim_token:
                    dedupe_inc("claimed")
                    db.commit()
                    return {"claimed": True, "own": True, "hit_seq": 0,
                            "hit_created_at": _created, "hit_claim_token": _token,
                            "hit_key": _key or dedupe_key}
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
            return _allow
    except Exception as e:
        log.warning(f"claim_pr_review_dedupe_guard failed ({repo_key}/{dedupe_key}): {e}")
        dedupe_inc("error")
        return _allow


def purge_stale_pr_review_dedupe_guards(window_seconds: int = 0) -> int:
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
    if not event_seq or not isinstance(payload, dict):
        return True
    try:
        with db_lock:
            c = db.cursor()
            _register_pr_review_dedupe_keys(c, repo_key, payload, int(event_seq))
            db.commit()
        return True
    except Exception as e:
        log.warning(f"register_pr_review_dedupe_keys failed repo={repo_key} "
                    f"seq={event_seq}: {e}")
        return False


EVENT_AGENT_LOGS_TABLE = "grape_t_event_agent_logs"
AGENT_LOGS_MAX_ROWS = 500
AGENT_LOGS_MAX_BYTES = 262_144
AGENT_LOG_ENTRY_MAX_BYTES = 8 * 1024

_APPEND_RETRYABLE = ("UNIQUE", "Duplicate", "1062", "1213", "1205")

_APPEND_DROP_COUNT = 0


def agent_logs_append_drop_count() -> int:
    return _APPEND_DROP_COUNT


def _agent_log_serialize(data) -> tuple[str, int]:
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
                else:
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
            except Exception as _swallow_e:
                log.warning(f"append_event_agent_logs: swallowed exception: {_swallow_e}")
                _record_swallowed("event_store.append_event_agent_logs")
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
    try:
        _data = json.dumps(item.get("data"), ensure_ascii=False, default=str, sort_keys=True)
    except Exception:
        _data = str(item.get("data"))
    return (str(item.get("type") or "log"),
            str(item.get("ts") or item.get("time") or ""),
            _data)


def _agent_logs_from_legacy_items(raw) -> list[dict]:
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
