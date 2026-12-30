
from __future__ import annotations

import asyncio

import json

import os

import re

import threading

import time

from datetime import datetime, timedelta, timezone

from typing import Any

from src.kernel.config import CONFIG_DIR, log
from src.kernel.issue_ident import (
    native_issue_number, is_actionable_issue_number,
)

from src.kernel.session_manager import db, db_lock
from src.api.pipeline_constants import (
    DEFAULT_CONFIRM_MINUTES,
    PAUSED_ISSUE_STATUSES,
    PIPELINE_SEGMENT_EVENT_TYPES,
    TARGET_SOURCE_LEGACY_TEXT,
    TARGET_SOURCE_NOT_HANDOFF,
    TARGET_SOURCE_PIPELINE,
    TARGET_SOURCE_TERMINAL,
    TARGET_SOURCE_TEXT,
    TARGET_SOURCE_UNKNOWN,
    TERMINAL_ISSUE_STAGES,
    TERMINAL_TASK_STATUSES,
)

PATROL_CONFIG_PATH = os.path.join(CONFIG_DIR, "patrol-config.json")

_DEFAULTS = {
    "interval_seconds": 300,
    "confirm_minutes": 10,
    "lookback_mode": "runtime",
    "compensate_enabled": True,
    "scan_enabled": True,
    "handoff_notify_webhook": "",
}

_INT_KEYS = ("interval_seconds", "confirm_minutes")

def _load_patrol_config(path: str = "") -> dict:
    cfg = dict(_DEFAULTS)
    path = path or PATROL_CONFIG_PATH
    try:
        if not os.path.exists(path):
            return cfg
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"顶层须为对象，得到 {type(data).__name__}")
    except Exception as e:
        log.warning(f"[patrol] {os.path.basename(path)} 读取失败（{e}），全部走默认")
        return cfg
    for k, default in _DEFAULTS.items():
        v = data.get(k)
        if v is None:
            continue
        try:
            if k in _INT_KEYS:
                if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                    raise ValueError(f"{k}={v!r} 须为正整数")
            elif k == "lookback_mode" and v not in ("audit", "runtime"):
                raise ValueError(f"lookback_mode={v!r} 须为 audit/runtime")
            elif k == "compensate_enabled" and not isinstance(v, bool):
                raise ValueError(f"compensate_enabled={v!r} 须为布尔")
            elif k == "scan_enabled" and not isinstance(v, bool):
                raise ValueError(f"scan_enabled={v!r} 须为布尔")
            elif k == "handoff_notify_webhook" and not isinstance(v, str):
                raise ValueError(f"handoff_notify_webhook={v!r} 须为字符串")
            cfg[k] = v
        except ValueError as e:
            log.warning(f"[patrol] {os.path.basename(path)} 配置非法（{e}），该键走默认 {default!r}")
    return cfg

_cfg = _load_patrol_config()

_INTERVAL_META = "patrol:interval_seconds"

_CONFIRM_META = "patrol:confirm_minutes"

_LOOKBACK_META = "patrol:lookback_mode"

_COMPENSATE_ENABLED_META = "patrol:compensate_enabled"

_COMPENSATE_BLOCKLIST_META = "patrol:compensate_blocklist"

_SCAN_ENABLED_META = "patrol:scan_enabled"

_HANDOFF_NOTIFY_WEBHOOK_META = "patrol:handoff_notify_webhook"

_HANDOFF_NOTIFY_INTERVAL_META = "patrol:handoff_notify_interval_minutes"

_HANDOFF_NOTIFY_MAX_ITEMS_META = "patrol:handoff_notify_max_items"

_HANDOFF_NOTIFY_LAST_META = "patrol:handoff_notify_last"

_HANDOFF_NOTIFY_DEFAULT_MINUTES = 0

_HANDOFF_NOTIFY_DEFAULT_MAX_ITEMS = 10

_META_KEY_OF = {
    "interval_seconds": _INTERVAL_META,
    "confirm_minutes": _CONFIRM_META,
    "lookback_mode": _LOOKBACK_META,
    "compensate_enabled": _COMPENSATE_ENABLED_META,
    "scan_enabled": _SCAN_ENABLED_META,
    "handoff_notify_webhook": _HANDOFF_NOTIFY_WEBHOOK_META,
}

def _meta_int(key: str, default: int, minimum: int = 1) -> int:
    raw = _meta_value(key)
    if not raw:
        return default
    try:
        v = int(raw)
        if v < minimum:
            raise ValueError(f"< {minimum}")
        return v
    except ValueError as e:
        log.warning(f"[patrol] {key}={raw!r} 非法（{e}），按默认 {default} 处理（fail-fast 不静默）")
        return default

def _meta_mode(default: str) -> str:
    raw = _meta_value(_LOOKBACK_META)
    if not raw:
        return default
    if raw in ("audit", "runtime"):
        return raw
    log.warning(f"[patrol] {_LOOKBACK_META}={raw!r} 须为 audit/runtime，按默认 {default!r} 处理")
    return default

def patrol_runtime_config() -> dict:
    return {
        "interval_seconds": _meta_int(_INTERVAL_META, _cfg["interval_seconds"]),
        "confirm_minutes": _meta_int(_CONFIRM_META, _cfg["confirm_minutes"]),
        "lookback_mode": _meta_mode(_cfg["lookback_mode"]),
        "compensate_enabled": compensate_enabled(),
        "scan_enabled": scan_enabled(),
    }

def _seed_meta_from_file() -> int:
    seeded = []
    try:
        from src.domains.mgmt.user.db import get_meta_value, set_meta_value
        for k, mkey in _META_KEY_OF.items():
            v = _cfg.get(k)
            if v is None:
                continue
            if (get_meta_value(mkey) or "").strip():
                continue
            sval = str(v).lower() if isinstance(v, bool) else str(v)
            set_meta_value(mkey, sval)
            seeded.append(mkey)
        if seeded:
            log.info(f"[patrol] 配置文件 seed 进 meta（此后以表为准）: {seeded}")
    except Exception as e:
        log.warning(f"[patrol] 配置 seed 失败（继续以代码默认+meta 为准）: {e}")
    return len(seeded)

_LOOKBACK_RUNTIME_DAYS = 7

_RUNNING_ZOMBIE_HOURS = 2

_QUEUED_ZOMBIE_HOURS = 24

_DISPATCH_STALL_META = "patrol:dispatch_stall_seconds"

_ENGINE_HEARTBEAT_SECONDS = 15
_DISPATCH_STALL_MIN_SECONDS = 2 * _ENGINE_HEARTBEAT_SECONDS


_LEADER_TTL_MULTIPLIER = 2

from src.domains.mgmt import public as _mgmt_patrol
from src.domains.runtime import public as _rt_patrol

_LEADER_KEY = "patrol:leader"

HANDOFF_KEY_TEMPLATE = "handoff:{task_id}:{target_agent}"

def handoff_idempotency_key(task_id: str, target_agent: str) -> str:
    if not task_id or not str(task_id).strip() or not target_agent or not str(target_agent).strip():
        raise ValueError(f"handoff key requires non-empty task_id and target_agent "
                         f"(got task_id={task_id!r}, target_agent={target_agent!r})")
    return HANDOFF_KEY_TEMPLATE.format(task_id=str(task_id).strip(),
                                       target_agent=str(target_agent).strip())

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _parse_dt(s: str):
    if not s:
        return None
    s = s.strip()
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        try:
            from src.kernel.time_utils import _db_backend
            if _db_backend() == "mysql":
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            else:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt

def _minutes_since(dt) -> float:
    if dt is None:
        return -1.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 60.0

def _meta_value(key: str) -> str:
    try:
        from src.domains.mgmt.user.db import get_meta_value
        return (get_meta_value(key) or "").strip()
    except Exception:
        return ""

def compensate_enabled() -> bool:
    raw = _meta_value(_COMPENSATE_ENABLED_META)
    if not raw:
        return bool(_cfg["compensate_enabled"])
    val = raw.strip().lower()
    if val in ("1", "true", "yes"):
        return True
    if val in ("0", "false", "no"):
        return False
    log.warning(f"[patrol] invalid {_COMPENSATE_ENABLED_META}={raw!r}, treated as false")
    return False

def scan_enabled() -> bool:
    raw = _meta_value(_SCAN_ENABLED_META)
    if not raw:
        return bool(_cfg.get("scan_enabled", _DEFAULTS["scan_enabled"]))
    val = raw.strip().lower()
    if val in ("1", "true", "yes"):
        return True
    if val in ("0", "false", "no"):
        return False
    log.warning(f"[patrol] invalid {_SCAN_ENABLED_META}={raw!r}, treated as false")
    return False

def compensate_repo_blocked(repo_key: str) -> bool:
    raw = _meta_value(_COMPENSATE_BLOCKLIST_META)
    if not raw:
        return False
    items = [x.strip() for x in raw.split(",") if x.strip()]
    if "*" in items:
        return True
    return repo_key in items

def _leader_expired(cur: str, cutoff: str) -> bool:
    if not cur:
        return True
    ts = cur.split("|", 1)[1] if "|" in cur else cur
    return ts < cutoff

def claim_patrol_leader(holder: str, interval_seconds: int) -> bool:
    cutoff = datetime.fromtimestamp(
        time.time() - interval_seconds * _LEADER_TTL_MULTIPLIER,
        tz=timezone.utc).isoformat()
    new_val = f"{holder}|{_now_iso()}"
    try:
        return _rt_patrol.claim_meta_lease(_LEADER_KEY, holder, new_val, cutoff)
    except Exception as e:
        log.warning(f"[patrol] leader claim failed: {e}")
        return False


def extract_next_step(result_text: str) -> str:
    if not result_text:
        return ""
    try:
        data = json.loads(result_text)
        if isinstance(data, dict):
            return str(data.get("next_step") or "").strip()
    except Exception:
        pass
    return ""

_PR_SUB_PREFIX = "#pr_"
_NEXT_STEP_RE = re.compile(r"^a2a[-:]\s*([a-zA-Z0-9_\-]+)", re.IGNORECASE)

def parse_target_agent(next_step: str) -> str:
    m = _NEXT_STEP_RE.match((next_step or "").strip())
    return m.group(1).strip().lower() if m else ""

_LEGACY_A2A_LINE_RE = re.compile(
    r"(?im)^\s*A2A\s*[:：]?\s*(?:→|->)?\s*([a-zA-Z][a-zA-Z0-9_\-]*)\b.*$")


def extract_legacy_text_handoff(result_text: str) -> str:
    if not result_text:
        return ""
    raw = str(result_text)
    candidates = [raw]
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for k in ("conclusion", "issue_summary", "result_text"):
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    candidates.insert(0, v)
    except Exception as e:
        log.debug(f"[patrol] legacy A2A text: conclusion JSON parse skipped: {e}")
    for text in candidates:
        m = _LEGACY_A2A_LINE_RE.search(text or "")
        if m:
            agent = m.group(1).strip().lower()
            if agent and agent not in ("done", "pending_review"):
                log.info(f"[a2a-handoff-audit] source=legacy_text target={agent} "
                         f"line={m.group(0).strip()[:80]!r}")
                return agent
    return ""


def _is_pr_subscription_chain(issue_id: str) -> bool:
    return (issue_id or "").startswith(_PR_SUB_PREFIX)


_MISS: Any = object()


class _ScanEvidence:

    __slots__ = ("terminal", "terminal_keys", "events", "event_keys",
                 "seqs", "seq_keys", "downstream", "downstream_repos",
                 "stage", "derived", "subtask", "incomplete")

    def __init__(self):
        self.terminal: dict = {}
        self.terminal_keys: set = set()
        self.events: dict = {}
        self.event_keys: set = set()
        self.seqs: dict = {}
        self.seq_keys: set = set()
        self.downstream: dict = {}
        self.downstream_repos: set = set()
        self.stage: dict = {}
        self.derived: dict = {}
        self.subtask: dict = {}
        self.incomplete: set = set()

    def terminal_status(self, repo_key: str, native_num: str):
        key = (repo_key, native_num)
        if key not in self.terminal_keys:
            return _MISS
        return self.terminal.get(key)

    def a2a_rows(self, repo_key: str, issue_id: str):
        key = (repo_key, issue_id)
        if key not in self.event_keys:
            return _MISS
        return self.events.get(key) or []

    def task_seq(self, task_id: str):
        if task_id not in self.seq_keys:
            return _MISS
        return self.seqs.get(task_id, 0)

    def downstream_rows(self, repo_key: str, issue_id: str, agent_type: str):
        if repo_key not in self.downstream_repos:
            return _MISS
        return self.downstream.get((repo_key, issue_id, agent_type)) or []


_EVIDENCE = None


def _evidence():
    return _EVIDENCE


def _build_evidence(prefiltered: list) -> _ScanEvidence:
    ev = _ScanEvidence()
    nums_by_repo: dict = {}
    pairs: list = []
    seen_pairs: set = set()
    task_ids: list = []
    repos: list = []
    for (_tid, repo_key, issue_id, agent_type, completed_at, _age) in prefiltered:
        if repo_key and repo_key not in repos:
            repos.append(repo_key)
        num = str(issue_id or "").lstrip("#")
        if repo_key and num and not num.startswith("pr_"):
            nums_by_repo.setdefault(repo_key, []).append(_native_issue_number(num))
        if repo_key and issue_id and (repo_key, issue_id) not in seen_pairs:
            seen_pairs.add((repo_key, issue_id))
            pairs.append((repo_key, issue_id))
        if _tid:
            task_ids.append(_tid)
    for repo_key, nums in nums_by_repo.items():
        uniq = list(dict.fromkeys(nums))
        try:
            got = _rt_patrol.issue_statuses_by_numbers(repo_key, uniq)
        except Exception as e:
            log.warning(f"[patrol] issue status batch prefetch failed repo={repo_key}: {e}")
            continue
        for num in uniq:
            ev.terminal_keys.add((repo_key, str(num)))
        for num, status in got.items():
            ev.terminal[(repo_key, str(num))] = status
    for repo_key, nums in nums_by_repo.items():
        uniq = list(dict.fromkeys(nums))
        try:
            cards = _rt_patrol.issue_card_batch(repo_key, uniq)
        except Exception as e:
            log.warning(f"[patrol] issue card batch prefetch failed repo={repo_key}: {e}")
            continue
        by_num = {str(num): cand[2] for cand in prefiltered
                  if cand[1] == repo_key
                  for num in [_native_issue_number(str(cand[2] or "").lstrip("#"))]}
        for num, (stage, parent, sub) in cards.items():
            raw_issue = by_num.get(str(num))
            if not raw_issue:
                continue
            if str(stage or "").strip():
                ev.stage[(repo_key, str(raw_issue))] = str(stage).strip()
            try:
                _sub = int(sub or 0)
            except (TypeError, ValueError):
                _sub = 0
            ev.subtask[(repo_key, str(raw_issue))] = (
                str(parent or "").strip() if _sub == 1 and parent else "")
    if pairs:
        got: dict = {}
        confirmed: set = set()
        try:
            got = _rt_patrol.a2a_events_by_issues(pairs)
        except Exception as e:
            log.warning(f"[patrol] a2a evidence batch prefetch failed: {e}")
        else:
            confirmed = set(getattr(got, "completed_keys", None) or ())
        confirmed &= set(pairs)
        missing = [p for p in pairs if p not in confirmed]
        if missing:
            ev.incomplete.add("a2a")
            log.warning(f"[patrol] a2a evidence batch incomplete: {len(missing)}/"
                        f"{len(pairs)} keys fall back to single-row queries")
        for pair in confirmed:
            ev.event_keys.add(pair)
            rows = got.get(pair) or []
            if rows:
                ev.events[pair] = rows
    if task_ids:
        try:
            ev.seqs.update(_rt_patrol.task_event_seqs(list(dict.fromkeys(task_ids))))
            ev.seq_keys.update(str(t) for t in task_ids)
        except Exception as e:
            log.warning(f"[patrol] task event_seq batch prefetch failed: {e}")
    done_all = [str(c[4] or "") for c in prefiltered if c[4]]
    if repos and done_all:
        earliest = min(_parse_dt(x) or datetime.max.replace(tzinfo=timezone.utc)
                       for x in done_all)
        iso = earliest.isoformat()
        space = earliest.strftime("%Y-%m-%d %H:%M:%S")
        try:
            rows = _rt_patrol.tasks_created_at_by_repos(repos, iso, space)
        except Exception as e:
            log.warning(f"[patrol] L2 created_at batch prefetch failed: {e}")
            rows = {}
        else:
            ev.downstream_repos.update(repos)
        for (rk, iid, agent), created_list in rows.items():
            ev.downstream[(rk, iid, agent)] = created_list
    return ev


def issue_terminal(repo_key: str, issue_id: str) -> str:
    if not repo_key or not issue_id:
        return ""
    num = str(issue_id).lstrip("#")
    if not num or num.startswith("pr_"):
        return ""
    native = _native_issue_number(num)
    _ev = _evidence()
    _cached = _ev.terminal_status(repo_key, str(native)) if _ev is not None else _MISS
    if _cached is _MISS:
        row = _rt_patrol.read_one_any("issue_status_by_repo_number",
                                      (repo_key, native))
        status = (row[0] or "").strip() if row else ""
    else:
        status = str(_cached or "").strip()
    if status in TERMINAL_TASK_STATUSES or status in PAUSED_ISSUE_STATUSES:
        return status
    return ""

def issue_stage_value(repo_key: str, issue_id: str) -> str:
    if not repo_key or not issue_id:
        return ""
    num = str(issue_id).lstrip("#")
    if not is_actionable_issue_number(num):
        return ""
    _ev = _evidence()
    _ckey = (repo_key, str(issue_id))
    if _ev is not None and _ckey in _ev.stage:
        return _ev.stage[_ckey]
    stage = ""
    try:
        row = _rt_patrol.read_one_any("issue_stage_by_repo_number", (repo_key, native_issue_number(num)))
        if row and row[0]:
            stage = str(row[0]).strip()
    except Exception as e:
        log.warning(f"[patrol] issue stage read failed repo={repo_key} issue={issue_id}: {e}")
    if not stage:
        try:
            from src.api.session_store import get_issue_stage
            st = get_issue_stage(repo_key, issue_id) or {}
            stage = str(st.get("stage") or "").strip()
        except Exception:
            stage = ""
    if _ev is not None:
        _ev.stage[_ckey] = stage
    return stage


def has_newer_issue_event(repo_key: str, issue_id: str, completed_at: str) -> bool:
    done_dt = _parse_dt(completed_at)
    if done_dt is None or not repo_key or not issue_id:
        return False
    types = tuple(PIPELINE_SEGMENT_EVENT_TYPES)
    _ev = _evidence()
    if _ev is not None and set(types) == {"a2a_event"}:
        _cached = _ev.a2a_rows(repo_key, issue_id)
        if _cached is not _MISS:
            for _row in _cached:
                dt = _parse_dt(_row[0] or "")
                if dt is not None and dt > done_dt:
                    return True
            return False
    try:
        rows = _rt_patrol.event_created_ats_by_types(repo_key, issue_id, types)
    except Exception as e:
        log.warning(f"[patrol] newer-segment check failed repo={repo_key} issue={issue_id}: {e}")
        return False
    for (created,) in rows:
        dt = _parse_dt(created or "")
        if dt is not None and dt > done_dt:
            return True
    return False


HANDOFF_LIVE_EVENT_STATUSES = (
    "queued", "dispatched", "running", "completed", "pending",
)


def structured_handoff_exists(repo_key: str, issue_id: str, task_id: str) -> bool:
    if not repo_key or not issue_id or not task_id:
        return False
    _ev = _evidence()
    _seq_cached = _MISS
    _rows_cached = _MISS
    if _ev is not None:
        _seq_cached = _ev.task_seq(str(task_id))
        _rows_cached = _ev.a2a_rows(repo_key, issue_id)
    if _seq_cached is not _MISS:
        source_seq = int(_seq_cached or 0)
    else:
        try:
            row = _rt_patrol.read_one_any("task_event_seq", (task_id,))
            source_seq = int((row[0] if row else 0) or 0)
        except Exception as e:
            log.warning(f"[patrol] structured handoff source seq read failed task={task_id}: {e}")
            return False
    if source_seq <= 0:
        return False
    if _rows_cached is not _MISS:
        rows = _rows_cached
    else:
        try:
            rows = _rt_patrol.read_all_any("event_payload_status_a2a", (repo_key, issue_id))
        except Exception as e:
            log.warning(f"[patrol] structured handoff evidence query failed "
                        f"repo={repo_key} issue={issue_id}: {e}")
            return False
    for row in rows:
        if len(row) >= 4:
            _created, _agent, ev_status, payload_raw = row[0], row[1], row[2], row[3]
        else:
            payload_raw, ev_status = row[0], row[1]
        if str(ev_status or "").strip().lower() not in HANDOFF_LIVE_EVENT_STATUSES:
            continue
        try:
            payload = payload_raw
            if isinstance(payload_raw, str):
                payload = json.loads(payload_raw or "{}")
            if not isinstance(payload, dict):
                continue
            ref = int(payload.get("source_seq")
                      or payload.get("source_event_seq")
                      or payload.get("ref_seq") or 0)
        except Exception as e:
            log.debug(f"[patrol] structured handoff: skip unparsable payload: {e}")
            continue
        if ref == source_seq:
            return True
    return False


def derive_next_target_from_scene(repo_key: str, issue_id: str, agent_type: str) -> str:
    _ev = _evidence()
    _ckey = (repo_key, str(issue_id), str(agent_type or ""))
    if _ev is not None and _ckey in _ev.derived:
        return _ev.derived[_ckey]
    target = _derive_next_target_from_scene_uncached(repo_key, issue_id, agent_type)
    if _ev is not None:
        _ev.derived[_ckey] = target
    return target


def _derive_next_target_from_scene_uncached(repo_key: str, issue_id: str,
                                            agent_type: str) -> str:
    try:
        from src.api.a2a_dispatch_guard import resolve_scene, pipeline_order
        _scene_id, nodes = resolve_scene(repo_key, str(issue_id or "").lstrip("#"))
        order = pipeline_order(nodes or [])
    except Exception as e:
        log.warning(f"[patrol] derive next target failed repo={repo_key} issue={issue_id}: {e}")
        return ""
    if not order:
        return ""
    stage = issue_stage_value(repo_key, issue_id)
    cur = ""
    if agent_type and str(agent_type).strip() in order:
        cur = str(agent_type).strip()
    elif stage in order:
        cur = stage
    if not cur:
        return ""
    idx = order.index(cur)
    if idx + 1 >= len(order):
        return ""
    nxt = order[idx + 1]
    if nxt in TERMINAL_ISSUE_STAGES:
        return ""
    return nxt


def resolve_handoff_target(repo_key: str, issue_id: str, agent_type: str,
                           result_text: str = "") -> tuple[str, str]:
    next_step = extract_next_step(result_text or "")
    target = parse_target_agent(next_step)
    if target and target not in TERMINAL_ISSUE_STAGES:
        return target, TARGET_SOURCE_TEXT
    if target in TERMINAL_ISSUE_STAGES:
        return "", TARGET_SOURCE_TERMINAL
    if next_step and next_step.lower().startswith("a2a"):
        return "", TARGET_SOURCE_UNKNOWN
    if next_step:
        return "", TARGET_SOURCE_NOT_HANDOFF
    legacy = extract_legacy_text_handoff(result_text or "")
    if legacy:
        return legacy, TARGET_SOURCE_LEGACY_TEXT
    if not next_step:
        derived = derive_next_target_from_scene(repo_key, issue_id, agent_type)
        if derived:
            return derived, TARGET_SOURCE_PIPELINE
        stage = issue_stage_value(repo_key, issue_id)
        if stage in TERMINAL_ISSUE_STAGES:
            return "", TARGET_SOURCE_TERMINAL
    return "", TARGET_SOURCE_UNKNOWN


def l1_event_exists(repo_key: str, issue_id: str, completed_at: str,
                    target_agent: str = "") -> bool:
    done_dt = _parse_dt(completed_at)
    if done_dt is None:
        return False
    _ev = _evidence()
    _cached = _ev.a2a_rows(repo_key, issue_id) if _ev is not None else _MISS
    if _cached is not _MISS:
        for row in _cached:
            created = row[0]
            evt_agent = str(row[1] or "").strip().lower() if len(row) > 1 else ""
            evt_status = str(row[2] or "").strip().lower() if len(row) > 2 else ""
            if evt_status == "failed":
                continue
            evt_dt = _parse_dt(created or "")
            if evt_dt is None or evt_dt < done_dt:
                continue
            if target_agent and evt_agent != str(target_agent).strip().lower():
                continue
            return True
        return False
    rows = _rt_patrol.read_all_any("event_a2a_created_agent", (repo_key, issue_id))
    for row in rows:
        created = row[0]
        evt_agent = str(row[1] or "").strip().lower() if len(row) > 1 else ""
        evt_dt = _parse_dt(created or "")
        if evt_dt is None or evt_dt < done_dt:
            continue
        if target_agent and evt_agent != str(target_agent).strip().lower():
            continue
        return True
    return False

def l2_downstream_exists(repo_key: str, issue_id: str, target_agent: str,
                         completed_at: str, parent_issue: str = "") -> bool:
    done_dt = _parse_dt(completed_at)
    if done_dt is None:
        return False
    if parent_issue:
        _key_issue, _agent_for_key = parent_issue, target_agent
    else:
        if not target_agent:
            return False
        _key_issue, _agent_for_key = issue_id, target_agent
    _ev = _evidence()
    if _ev is not None:
        _cached = _ev.downstream_rows(repo_key, _key_issue, _agent_for_key)
        if _cached is not _MISS:
            for created in _cached:
                dt = _parse_dt(created or "")
                if dt is not None and dt > done_dt:
                    return True
            return False
    if parent_issue:
        rows = _rt_patrol.read_all_any("task_created_at_by_agent",
                                       (repo_key, parent_issue, target_agent))
    else:
        if not target_agent:
            return False
        rows = _rt_patrol.read_all_any("task_created_at_by_agent",
                                      (repo_key, issue_id, target_agent))
    for (created,) in rows:
        dt = _parse_dt(created or "")
        if dt is not None and dt > done_dt:
            return True
    return False

def _subtask_parent(repo_key: str, issue_id: str) -> str:
    if not repo_key or not issue_id:
        return ""
    _ev = _evidence()
    _ckey = (repo_key, str(issue_id))
    if _ev is not None and _ckey in _ev.subtask:
        return _ev.subtask[_ckey]
    try:
        from src.api.session_store import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
    except Exception:
        st = {}
    try:
        sub = int(st.get("is_subtask_mode") or 0)
    except (TypeError, ValueError):
        sub = 0
    parent = (st.get("parent_issue_id") or "").strip()
    result = parent if (sub == 1 and parent) else ""
    if _ev is not None:
        _ev.subtask[_ckey] = result
    return result

def _resolve_owner(repo_key: str) -> "str | int":
    try:
        _host = _mgmt_patrol.managed_repo_host_user(repo_key)
        if _host:
            return _host
    except Exception:
        pass
    try:
        _adm = _mgmt_patrol.repo_admin_user_id(repo_key)
        if _adm:
            return str(_adm)
    except Exception:
        pass
    return 0

def _known_task_ids() -> set:
    try:
        return _mgmt_patrol.patrol_findings_known()
    except Exception:
        return set()

def _known_episodes() -> dict:
    try:
        return _mgmt_patrol.patrol_findings_known_episodes()
    except Exception:
        return {}


def _finding_episode(f: dict) -> str:
    try:
        detail = json.loads(f.get("detail") or "{}")
    except Exception:
        detail = {}
    return str((detail or {}).get("completed_at") or f.get("task_id") or "")


def _episode_already_known(kind: str, task_id: str, episode: str,
                           known_episodes: dict | None) -> bool:
    if not known_episodes:
        return True
    episodes = known_episodes.get((kind, task_id))
    if not episodes:
        return True
    return str(episode or "") in episodes


def insert_findings_batch(findings: list, chunk: int = 500) -> int:
    if not findings:
        return 0
    owner_cache = {rk: _resolve_owner(rk) for rk in
                   {f.get("repo_key") or "" for f in findings}}
    import uuid as _uuid

    now = _now_iso()
    rows = [(str(_uuid.uuid4()), f.get("kind") or "",
             f.get("task_id") or "", int(f.get("event_seq") or 0),
             f.get("repo_key") or "", f.get("issue_id") or "",
             owner_cache.get(f.get("repo_key") or "", 0),
             f.get("detail") or "", f.get("suggestion") or "",
             "open", "", now, now) for f in findings]
    return _mgmt_patrol.patrol_findings_insert_many(rows, chunk)

def insert_finding(kind: str, task_id: str = "", event_seq: int = 0,
                   repo_key: str = "", issue_id: str = "",
                   detail: str = "", suggestion: str = "") -> bool:
    import uuid as _uuid
    owner = _resolve_owner(repo_key)
    now = _now_iso()
    fid = str(_uuid.uuid4())
    try:
        return _mgmt_patrol.patrol_findings_insert_one(
            (fid, kind, task_id, event_seq, repo_key, issue_id, owner, detail,
             suggestion, "open", "", now, now))
    except Exception as e:
        log.warning(f"[patrol] insert finding failed ({kind}): {e}")
        return False




def handoff_notify_webhook() -> str:
    return _meta_value(_HANDOFF_NOTIFY_WEBHOOK_META)


def _post_webhook_text(hook: str, text: str) -> bool:
    import urllib.request
    body = json.dumps({"msg_type": "text",
                       "content": {"text": text}}).encode("utf-8")
    req = urllib.request.Request(hook, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=5).read()
        return True
    except Exception as e:
        log.warning(f"[patrol] handoff notify webhook failed: {e}")
        return False


def notify_handoff_findings(findings: list, now=None) -> int:
    if not findings:
        return 0
    hook = handoff_notify_webhook()
    if not hook:
        _observe_alert("no_channel")
        log.info(f"[patrol] handoff notify skipped: webhook 未配置 (new={len(findings)})")
        return 0
    interval = _meta_int(_HANDOFF_NOTIFY_INTERVAL_META,
                         _HANDOFF_NOTIFY_DEFAULT_MINUTES, minimum=0)
    if interval <= 0:
        _observe_alert("deferred")
        return 0
    cur = now or datetime.now(timezone.utc)
    last = _parse_dt(_meta_value(_HANDOFF_NOTIFY_LAST_META))
    if last is not None and (cur - last).total_seconds() < interval * 60:
        _observe_alert("deferred")
        log.info(f"[patrol] handoff notify deferred: {interval}min window not "
                 f"elapsed (new={len(findings)})")
        return 0
    lines = [(f"[Grape 交接异常] 新增 {len(findings)} 条链路停摆：agent 自报完成后"
              f"既没交下一棒，也没挂待审核/待澄清。")]
    max_items = _meta_int(_HANDOFF_NOTIFY_MAX_ITEMS_META,
                          _HANDOFF_NOTIFY_DEFAULT_MAX_ITEMS, minimum=1)
    for f in findings[:max_items]:
        try:
            detail = json.loads(f.get("detail") or "{}")
        except Exception:
            detail = {}
        lines.append(
            f"- {f.get('repo_key')} {f.get('issue_id')} "
            f"{detail.get('agent_type') or '?'} → {detail.get('target_agent') or '未解析'}"
            f"（{detail.get('reason') or '-'}）")
    if len(findings) > max_items:
        lines.append(f"... 其余 {len(findings) - max_items} 条见 GET /api/patrol/findings")
    lines.append("巡检补偿开启时链路会被自动补发；本通知用于定位「谁漏了交接」。")
    if not _post_webhook_text(hook, "\n".join(lines)):
        _observe_alert("failed")
        return 0
    try:
        from src.domains.mgmt.user.db import set_meta_value
        set_meta_value(_HANDOFF_NOTIFY_LAST_META, cur.isoformat())
    except Exception as e:
        log.warning(f"[patrol] handoff notify stamp failed: {e}")
    _observe_alert("sent")
    log.info(f"[patrol] handoff notify sent: {len(findings)} findings")
    return 1


def _stalled_reason_label(reason: str, kind: str = "") -> str:
    if reason == "question_unanswered":
        return "结果含提问但未进入待澄清"
    if reason == "no_handoff_evidence":
        return "未交接（完成后无下一棒/未挂待审核）"
    return {
        "dispatch_stalled": "事件派发卡死（未被认领/派发失败）",
    }.get(str(kind or ""), str(reason or kind or "无有效进展"))


def notify_patrol_findings(findings: list, known: set | None = None,
                           known_episodes: dict | None = None) -> int:
    if not findings:
        return 0
    if known is None:
        known = _known_task_ids()
        known_episodes = _known_episodes() if known_episodes is None else known_episodes
    new = [f for f in findings
           if not ((f.get("kind"), f.get("task_id")) in known
                   and _episode_already_known(
                       str(f.get("kind") or ""), str(f.get("task_id") or ""),
                       _finding_episode(f), known_episodes))]
    if not new:
        return 0
    seqs = {}
    tids = [str(f.get("task_id") or "") for f in new if f.get("task_id")]
    try:
        if tids:
            seqs = _rt_patrol.task_event_seqs(tids)
    except Exception as e:
        log.warning(f"[patrol] stalled notify event_seq prefetch failed: {e}")
    sent = 0
    for f in new:
        try:
            repo_key = str(f.get("repo_key") or "")
            issue_id = str(f.get("issue_id") or "")
            if not repo_key or not issue_id:
                continue
            try:
                detail = json.loads(f.get("detail") or "{}")
            except Exception:
                detail = {}
            stage = str(detail.get("agent_type") or "")
            try:
                minutes = round(float(detail.get("age_minutes") or 0), 1)
            except (TypeError, ValueError):
                minutes = 0.0
            reason = _stalled_reason_label(str(detail.get("reason") or ""),
                                           str(f.get("kind") or ""))
            question_text = str(detail.get("question_text") or "")
            tid = str(f.get("task_id") or "")
            episode = str(detail.get("completed_at") or tid or "")
            _num = issue_id.lstrip("#")
            retry_url = ""
            seq = int(seqs.get(tid) or f.get("event_seq") or 0)
            if seq > 0:
                try:
                    from src.domains.runtime.handoff_guard import event_detail_url
                    retry_url = event_detail_url(
                        {"repo_key": repo_key, "event_seq": seq})
                except Exception:
                    retry_url = ""
            text = (f"⏳ 流水线停滞：{repo_key} #{_num}\n"
                    f"- 阶段：{stage or '未知'}\n"
                    f"- 停滞时长：{int(round(minutes))} 分钟\n"
                    f"- 原因：{reason}")
            if question_text:
                text += f"\n- 问题原文：{question_text[:200]}"
            _res = _rt_patrol.dispatch_observability_notification(
                repo_key=repo_key, issue_number=_num, kind="stalled", text=text,
                discriminator=f"{stage}:{episode}", stage=stage,
                stalled_minutes=minutes, reason=reason,
                question_text=question_text, retry_url=retry_url,
                event_url=retry_url)
            if isinstance(_res, dict) and (_res.get("issue_owner") or _res.get("repo_group")):
                sent += 1
        except Exception as e:
            log.warning(f"[patrol] stalled notify failed task={f.get('task_id')}: {e}")
    return sent


def _observe_alert(result: str) -> str:
    try:
        from src.kernel.handoff_metrics import observe_alert

        return observe_alert(result)
    except Exception as e:
        log.debug(f"[patrol] handoff alert metric skipped: {e}")
        return result


def _fetch_result_texts(task_ids: list, chunk: int = 500) -> dict:
    return _rt_patrol.tasks_result_texts(task_ids, chunk)

def _iter_completed_tasks(cutoff: str, chunk: int = 500):
    last_id = ""
    last_completed_at = cutoff or ""
    while True:
        rows = _rt_patrol.tasks_completed_page(cutoff, last_id, chunk,
                                              last_completed_at)
        if not rows:
            return
        _scan_batch_yield()
        for row in rows:
            yield row
        last_id = rows[-1][0]
        if cutoff:
            last_completed_at = rows[-1][4] or ""

def _prefilter_completed_tasks(lookback_cutoff_iso: str, known: set,
                               known_episodes: dict | None = None,
                               timings: dict | None = None,
                               timing_key: str = "broken.prefilter") -> list:
    t_phase = time.time()
    confirm_minutes = int(patrol_runtime_config().get("confirm_minutes")
                          or _DEFAULTS["confirm_minutes"])
    prefiltered = []
    for (tid, repo_key, issue_id, agent_type, completed_at) in _iter_completed_tasks(
            lookback_cutoff_iso):
        try:
            if ("broken_chain", tid) in known and _episode_already_known(
                    "broken_chain", tid, completed_at or tid, known_episodes):
                continue
            if _is_pr_subscription_chain(issue_id or "") or not repo_key or not issue_id:
                continue
            done_dt = _parse_dt(completed_at or "")
            age_min = _minutes_since(done_dt)
            if age_min < 0 or age_min < confirm_minutes:
                continue
            prefiltered.append((tid, repo_key, issue_id, agent_type,
                                completed_at, age_min))
        except Exception as e:
            log.warning(f"[patrol] prefilter failed task={tid}: {e}")
    if timings is not None:
        timings[timing_key] = int((time.time() - t_phase) * 1000)
    return prefiltered

def detect_broken_chains(lookback_cutoff_iso: str = "", known: set = None,
                          timings: dict = None, known_episodes: dict | None = None,
                          prefiltered: list | None = None,
                          evidence: _ScanEvidence | None = None) -> list[dict]:
    findings = []
    if known is None:
        known = _known_task_ids()
    if prefiltered is None:
        prefiltered = _prefilter_completed_tasks(
            lookback_cutoff_iso, known, known_episodes, timings)
    if not prefiltered:
        if timings is not None:
            timings["broken.candidates"] = 0
        return findings
    if evidence is None:
        t_phase = time.time()
        evidence = _build_evidence(prefiltered)
        if timings is not None:
            timings["broken.prefetch"] = int((time.time() - t_phase) * 1000)
    if timings is not None:
        timings["broken.candidates"] = len(prefiltered)
    t_phase = time.time()
    global _EVIDENCE
    survived = []
    _prev_evidence = _EVIDENCE
    _EVIDENCE = evidence
    try:
        for cand in prefiltered:
            try:
                if issue_terminal(cand[1], cand[2] or ""):
                    continue
                survived.append(cand)
            except Exception as e:
                log.warning(f"[patrol] broken-chain prefilter failed task={cand[0]}: {e}")
        if timings is not None:
            timings["broken.terminal"] = int((time.time() - t_phase) * 1000)
        t_phase = time.time()
        texts = _fetch_result_texts([t[0] for t in survived])
        if timings is not None:
            timings["broken.texts"] = int((time.time() - t_phase) * 1000)
        t_phase = time.time()
        for (tid, repo_key, issue_id, agent_type, completed_at, age_min) in survived:
            try:
                raw_text = texts.get(tid) or ""
                next_step = extract_next_step(raw_text)
                if structured_handoff_exists(repo_key, issue_id or "", tid):
                    continue
                target_agent, target_source = resolve_handoff_target(
                    repo_key, issue_id or "", agent_type or "", raw_text)
                if target_source in (TARGET_SOURCE_NOT_HANDOFF, TARGET_SOURCE_TERMINAL):
                    continue
                if target_agent:
                    if l1_event_exists(repo_key, issue_id, completed_at or "", target_agent):
                        continue
                    if l2_downstream_exists(repo_key, issue_id, target_agent, completed_at or "",
                                            _subtask_parent(repo_key, issue_id or "")):
                        continue
                if target_source not in (TARGET_SOURCE_TEXT, TARGET_SOURCE_LEGACY_TEXT):
                    if has_newer_issue_event(repo_key, issue_id or "", completed_at or ""):
                        continue
                _reason = ("no_handoff_text" if not next_step
                           else ("handoff_keyword_only" if target_source == TARGET_SOURCE_UNKNOWN
                                 else "handoff_missing"))
                findings.append({
                    "kind": "broken_chain",
                    "task_id": tid,
                    "event_seq": 0,
                    "repo_key": repo_key,
                    "issue_id": issue_id,
                    "detail": json.dumps({
                        "agent_type": agent_type or "",
                        "next_step": next_step,
                        "target_agent": target_agent,
                        "target_source": target_source,
                        "reason": _reason,
                        "completed_at": completed_at or "",
                        "age_minutes": round(age_min, 1),
                        "l1": "miss", "l2": "miss",
                    }, ensure_ascii=False),
                    "suggestion": (
                        f"文本无交棒声明，按场景序推导建议下一棒 → {target_agent}"
                        f"（仅告警，不自动派发，需人工确认）"
                        if target_source == TARGET_SOURCE_PIPELINE else
                        (f"补发交棒 → {target_agent}" if target_agent
                         else "段已完成但下一棒无法唯一确定，人工核对（needs_human）")),
                })
            except Exception as e:
                log.warning(f"[patrol] broken-chain judge failed task={tid}: {e}")
        if timings is not None:
            timings["broken.judge"] = int((time.time() - t_phase) * 1000)
    finally:
        _EVIDENCE = _prev_evidence
    return findings

def _engine_unreachable(runtime_id: int) -> bool:
    if not runtime_id or runtime_id <= 0:
        return False
    row = _rt_patrol.read_one_any("runtime_health_bits", (runtime_id,))
    if not row:
        return True
    cred_id, status, last_seen, installed, healthy = row
    if (cred_id or 0) > 0:
        if (status or "") != "online":
            return True
        if last_seen:
            dt = _parse_dt(last_seen)
            if dt is not None:
                from src.domains.runtime.engine.engine_select import _RUNTIME_STALE_SECONDS
                if (datetime.now(timezone.utc) - dt).total_seconds() > _RUNTIME_STALE_SECONDS:
                    return True
        return False
    return not (bool(installed) and bool(healthy))

def _scene_missing(repo_key: str, issue_id: str) -> bool:
    if not repo_key or not issue_id:
        return False
    try:
        from src.api.session_store import get_issue_stage
        st = get_issue_stage(repo_key, issue_id) or {}
        scene_id = (st.get("scene_id") or "").strip()
        if not scene_id:
            return False
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key)
        if cfg is None:
            return True
        return bool(cfg.get("fallback"))
    except Exception:
        return False

def detect_no_handoff_tasks(lookback_cutoff_iso: str = "", known: set | None = None,
                            timings: dict | None = None,
                            known_episodes: dict | None = None,
                            prefiltered: list | None = None,
                            evidence: _ScanEvidence | None = None) -> list[dict]:
    findings: list[dict] = []
    if known is None:
        known = _known_task_ids()
    if prefiltered is None:
        prefiltered = _prefilter_completed_tasks(
            lookback_cutoff_iso, known, known_episodes, timings,
            timing_key="no_handoff.prefilter")
    if not prefiltered:
        if timings is not None:
            timings["no_handoff.candidates"] = 0
        return findings
    global _EVIDENCE
    _prev_evidence = _EVIDENCE
    if evidence is None:
        evidence = _build_evidence(prefiltered)
    _EVIDENCE = evidence
    candidates: list = []
    try:
        for (tid, repo_key, issue_id, agent_type, completed_at, age_min) in prefiltered:
            try:
                if issue_terminal(repo_key, issue_id):
                    continue
                _native = _native_issue_number(str(issue_id).lstrip("#"))
                _cached = evidence.terminal_status(repo_key, str(_native))
                if _cached is not _MISS:
                    _st = str(_cached or "").strip()
                else:
                    _row = _rt_patrol.read_one_any(
                        "issue_status_by_repo_number", (repo_key, _native))
                    _st = (str(_row[0]).strip() if _row and _row[0] else "")
                if not _st:
                    continue
                if structured_handoff_exists(repo_key, issue_id or "", tid):
                    continue
                if has_newer_issue_event(repo_key, issue_id or "", completed_at or ""):
                    continue
                candidates.append((tid, repo_key, issue_id, agent_type, completed_at, age_min))
            except Exception as e:
                log.warning(f"[patrol] no-handoff judge failed task={tid}: {e}")
        _result_texts: dict = {}
        if candidates:
            try:
                _result_texts = _fetch_result_texts(list({row[0] for row in candidates}))
            except Exception as e:
                log.warning(f"[patrol] no-handoff result text batch fetch failed: {e}")
        for (tid, repo_key, issue_id, agent_type, completed_at, age_min) in candidates:
            try:
                _reason = "no_handoff_evidence"
                _question = ""
                _rt = _result_texts.get(tid, "") or ""
                if _rt:
                    try:
                        _is_question = bool(_rt_patrol.result_looks_like_question(_rt))
                    except Exception:
                        _is_question = False
                    if _is_question:
                        _reason = "question_unanswered"
                        _question = _rt.strip()[:200]
                _detail = {
                    "reason": _reason,
                    "agent_type": agent_type or "",
                    "completed_at": completed_at or "",
                    "age_minutes": round(max(age_min, 0), 1),
                }
                if _question:
                    _detail["question_text"] = _question
                findings.append({
                    "kind": "broken_chain",
                    "task_id": tid,
                    "event_seq": 0,
                    "repo_key": repo_key,
                    "issue_id": issue_id,
                    "detail": json.dumps(_detail, ensure_ascii=False),
                    "suggestion": ("任务已结束且完成后再无任何流水线事件：agent 既没交下一棒、"
                                   "也没挂待审核/待澄清。核对是否漏交接；确需人处置则挂 pending-review"),
                })
            except Exception as e:
                log.warning(f"[patrol] no-handoff judge failed task={tid}: {e}")
    finally:
        _EVIDENCE = _prev_evidence
    if timings is not None:
        timings["no_handoff.candidates"] = len(findings)
    return findings


def detect_zombies(known: set = None) -> list[dict]:
    findings = []
    running_hours = _RUNNING_ZOMBIE_HOURS
    queued_hours = _QUEUED_ZOMBIE_HOURS
    if known is None:
        known = _known_task_ids()
    _rt_probe_cache = {}
    _scene_probe_cache = {}
    running_rows = _rt_patrol.read_all_any("tasks_running_rows")
    queued_rows = _rt_patrol.read_all_any("tasks_queued_rows")
    for (tid, repo_key, issue_id, agent_type, runtime_id, started_at, created_at, stream_ended) in running_rows:
        try:
            if ("zombie_running_signal", tid) in known and int(stream_ended or 0) == 1:
                continue
            if ("zombie_running_window", tid) in known and int(stream_ended or 0) != 1:
                continue
            age_min = _minutes_since(_parse_dt((started_at or created_at) or ""))
            if int(stream_ended or 0) == 1:
                findings.append({
                    "kind": "zombie_running_signal", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "deterministic", "stream_ended": 1,
                                          "age_minutes": round(max(age_min, 0), 1)}, ensure_ascii=False),
                    "suggestion": "终信号已到状态未流转：Phase 3 终态化候选（走 scheduler 通道，勿在 patrol 写终态）",
                })
            elif age_min >= running_hours * 60:
                findings.append({
                    "kind": "zombie_running_window", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "low-confidence", "stream_ended": 0,
                                          "age_minutes": round(age_min, 1)}, ensure_ascii=False),
                    "suggestion": "无信号超窗：低置信登记，供 Phase 3 时长分布分析",
                })
        except Exception as e:
            log.warning(f"[patrol] zombie-running judge failed task={tid}: {e}")
    for (tid, repo_key, issue_id, agent_type, runtime_id, created_at) in queued_rows:
        try:
            if ("zombie_queued_dead", tid) in known or ("zombie_queued_window", tid) in known:
                continue
            age_min = _minutes_since(_parse_dt((created_at) or ""))
            rt_key = int(runtime_id or 0)
            if rt_key not in _rt_probe_cache:
                _rt_probe_cache[rt_key] = _engine_unreachable(rt_key)
            _unreachable = _rt_probe_cache[rt_key]
            scene_key = (repo_key or "", issue_id or "")
            if scene_key not in _scene_probe_cache:
                _scene_probe_cache[scene_key] = _scene_missing(*scene_key)
            _scene_gone = _scene_probe_cache[scene_key]
            if _unreachable or _scene_gone:
                findings.append({
                    "kind": "zombie_queued_dead", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "deterministic", "runtime_id": runtime_id or 0,
                                          "cause": "engine_unreachable" if _unreachable else "scene_missing",
                                          "age_minutes": round(max(age_min, 0), 1)}, ensure_ascii=False),
                    "suggestion": "引擎不可达或场景已不存在：永不调度，人工处置（重绑/取消）",
                })
            elif age_min >= queued_hours * 60:
                findings.append({
                    "kind": "zombie_queued_window", "task_id": tid, "event_seq": 0,
                    "repo_key": repo_key or "", "issue_id": issue_id or "",
                    "detail": json.dumps({"tier": "window", "age_minutes": round(age_min, 1)}, ensure_ascii=False),
                    "suggestion": "引擎在线但超 24h 未调度：登记观察",
                })
        except Exception as e:
            log.warning(f"[patrol] zombie-queued judge failed task={tid}: {e}")
    return findings

_DISPATCH_STALL_REASON_NO_RUNTIME = "no_runtime_unclaimed"
_DISPATCH_STALL_REASON_QUEUE_TIMEOUT = "queue_timeout_unclaimed"
_DISPATCH_STALL_REASON_DISPATCH_FAILED = "dispatch_failed"

_QUEUE_TIMEOUT_MARKERS = ("排队超时", "未被认领", "queue_timeout", "unclaimed")
_QUEUE_TIMEOUT_CODES = ("a2a_queue_dispatch_failed", "a2a_queue_dispatch_exception")
_DISPATCH_FAILED_CODES = ("dispatch_failed", "a2a_dispatch_failed", "a2a_dispatch_exception")


def dispatch_stall_seconds() -> int:
    return _meta_int(_DISPATCH_STALL_META,
                     _rt_patrol.patrol_dispatch_stall_threshold_seconds(),
                     minimum=_DISPATCH_STALL_MIN_SECONDS)


def _dispatch_stall_reason(status: str, result: str, payload_raw: str):
    payload = {}
    try:
        payload = json.loads(payload_raw or "{}") if payload_raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    diag = payload.get("_fail_diag") if isinstance(payload.get("_fail_diag"), dict) else {}
    code = str(diag.get("code") or "")
    text = f"{result or ''}"
    if code in _DISPATCH_FAILED_CODES or "[dispatch_failed]" in text or "[a2a_dispatch_failed]" in text:
        return _DISPATCH_STALL_REASON_DISPATCH_FAILED
    if code in _QUEUE_TIMEOUT_CODES or any(m in text for m in _QUEUE_TIMEOUT_MARKERS):
        return _DISPATCH_STALL_REASON_QUEUE_TIMEOUT
    return None


def detect_dispatch_stalled(lookback_cutoff_iso: str = "", known: set = None) -> list[dict]:
    findings = []
    if known is None:
        known = _known_task_ids()
    threshold = dispatch_stall_seconds()
    cutoff_dt = _parse_dt(lookback_cutoff_iso) if lookback_cutoff_iso else None
    rows = []
    try:
        rows += _rt_patrol.read_all_any("patrol_a2a_unclaimed_rows")
        rows += _rt_patrol.read_all_any("patrol_a2a_failed_dispatch_rows")
    except Exception as e:
        log.warning(f"[patrol] dispatch-stalled scan failed: {e}")
        return findings
    for (seq, repo_key, issue_id, agent_type, status, runtime, result,
         payload_raw, created_at, started_at, completed_at) in rows:
        try:
            _tid = f"event:{seq}"
            if ("dispatch_stalled", _tid) in known:
                continue
            if cutoff_dt is not None:
                _created_dt = _parse_dt((created_at or started_at) or "")
                if _created_dt is not None and _created_dt < cutoff_dt:
                    continue
            if status == "running":
                if str(runtime or "").strip():
                    continue
                age_min = _minutes_since(_parse_dt((created_at or started_at) or ""))
                if age_min * 60 < threshold:
                    continue
                reason = _DISPATCH_STALL_REASON_NO_RUNTIME
                detail = {
                    "reason": reason,
                    "status": "running",
                    "runtime": "",
                    "has_agent_task": False,
                    "agent_type": agent_type or "",
                    "age_minutes": round(max(age_min, 0), 1),
                }
                suggestion = ("A2A 事件 running 但 runtime 为空且无 agent_tasks 行（未派发成功）："
                              "核对派发是否经 run_a2a_dispatch 选引擎入队；必要时人工 redispatch")
            else:
                reason = _dispatch_stall_reason(status, result, payload_raw)
                if not reason:
                    continue
                age_min = _minutes_since(_parse_dt((completed_at or created_at) or ""))
                detail = {
                    "reason": reason,
                    "status": "failed",
                    "agent_type": agent_type or "",
                    "age_minutes": round(max(age_min, 0), 1),
                }
                if reason == _DISPATCH_STALL_REASON_QUEUE_TIMEOUT:
                    suggestion = ("A2A 事件排队超时未被认领（如 900s 硬窗口）："
                                  "检查引擎绑定/健康与认领链路，人工 redispatch 兜底")
                else:
                    suggestion = ("跨流水线 A2A 派发失败（dispatch_failed）："
                                  "查看事件 result 诊断，修复引擎可用性后人工重派")
            findings.append({
                "kind": "dispatch_stalled",
                "task_id": _tid,
                "event_seq": int(seq or 0),
                "repo_key": repo_key or "",
                "issue_id": issue_id or "",
                "detail": json.dumps(detail, ensure_ascii=False),
                "suggestion": suggestion,
            })
        except Exception as e:
            log.warning(f"[patrol] dispatch-stalled judge failed seq={seq}: {e}")
    return findings

def derive_stalled_issues(broken: list[dict]) -> list[dict]:
    by_issue: dict[tuple, list[dict]] = {}
    for f in broken:
        by_issue.setdefault((f["repo_key"], f["issue_id"]), []).append(f)
    stalled = []
    for (repo_key, issue_id), items in by_issue.items():
        stalled.append({
            "kind": "stalled_issue", "task_id": "", "event_seq": 0,
            "repo_key": repo_key, "issue_id": issue_id,
            "detail": json.dumps({"broken_task_ids": [i["task_id"] for i in items],
                                  "view": "issue-aggregate of broken_chain"}, ensure_ascii=False),
            "suggestion": items[0].get("suggestion") or "",
        })
    return stalled

_RETENTION_META = "patrol:findings_retention_days"

_RETENTION_DEFAULT_DAYS = 90

_TERMINAL_RETENTION_STATUSES = ("dismissed", "false_positive", "compensated",
                                "permanent_failure")

_SLOW_SCAN_WARN_MS = 30000

_SCAN_YIELD_META = "patrol:scan_yield_ms"

def scan_yield_seconds() -> float:
    return _meta_int(_SCAN_YIELD_META, 0, minimum=0) / 1000.0

def _scan_batch_yield():
    _seconds = scan_yield_seconds()
    time.sleep(_seconds if _seconds > 0 else 0)

def _scan_probes(cutoff: str) -> list:
    if cutoff:
        first = ("completed_cutoff", "tasks_probe_completed_cutoff", (cutoff,))
    else:
        first = ("completed_all", "tasks_probe_completed_all", ("",))
    return [first,
            ("running", "tasks_probe_running", ()),
            ("queued", "tasks_probe_queued", ()),
            ("unclaimed", "events_probe_unclaimed", ()),
            ("failed_dispatch", "events_probe_failed_dispatch", ())]

def _scan_probe_has_candidates(cutoff: str, timings: dict = None) -> bool:
    try:
        for label, name, params in _scan_probes(cutoff):
            started = time.time()
            try:
                hit = _rt_patrol.read_one_any(name, params) is not None
            finally:
                if timings is not None:
                    timings[label] = int((time.time() - started) * 1000)
            if hit:
                return True
    except Exception as e:
        log.warning(f"[patrol] scan probe failed (fail-open to full scan): {e}")
        return True
    return False

def _fmt_scan_timings(timings: dict) -> str:
    return " ".join(f"{k}={v}ms" for k, v in (timings or {}).items())

_EXPLAIN_SAMPLE_WINDOW_SECONDS = 600
_EXPLAIN_SAMPLE_LINE_MAX = 240
_EXPLAIN_SAMPLE_STATE: dict = {"ts": 0.0}

_PROBE_SAMPLE_CALLS = (
    ("tasks_completed_page_cutoff", ("", "", "", "", 1)),
    ("tasks_running_rows", ()),
    ("tasks_queued_rows", ()),
    ("patrol_a2a_unclaimed_rows", ()),
    ("patrol_a2a_failed_dispatch_rows", ()),
)

def _sanitize_sql_literals(sql: str) -> str:
    out = re.sub(r"'(?:[^']|'')*'", "?", sql or "")
    out = re.sub(r"\b\d+\b", "?", out)
    return out

def _slow_scan_explain_samples() -> list:
    now = time.time()
    if now - _EXPLAIN_SAMPLE_STATE["ts"] < _EXPLAIN_SAMPLE_WINDOW_SECONDS:
        return []
    _EXPLAIN_SAMPLE_STATE["ts"] = now
    lines = []
    for name, params in _PROBE_SAMPLE_CALLS:
        try:
            shape = _sanitize_sql_literals(_rt_patrol.named_query_sql(name))
            plan_rows = _rt_patrol.explain_named_query(name, params)
            plan = _sanitize_sql_literals(
                " | ".join(str(col) for row in plan_rows for col in row))
            lines.append(
                f"query={name} shape={shape[:120]} "
                f"plan={plan[:_EXPLAIN_SAMPLE_LINE_MAX]}".rstrip())
        except Exception as e:
            lines.append(f"query={name} explain failed: {str(e)[:80]}")
    return lines

def cleanup_terminal_findings(retention_days: int = -1) -> int:
    if retention_days < 0:
        retention_days = _meta_int(_RETENTION_META, _RETENTION_DEFAULT_DAYS,
                                   minimum=0)
    if retention_days == 0:
        return 0
    cutoff = datetime.fromtimestamp(
        time.time() - retention_days * 86400, tz=timezone.utc).isoformat()
    try:
        return _mgmt_patrol.patrol_findings_delete_terminal(_TERMINAL_RETENTION_STATUSES, cutoff)
    except Exception as e:
        log.warning(f"[patrol] findings retention cleanup failed: {e}")
        return 0

class PatrolScanInProgress(RuntimeError):
    pass

_scan_gate_lock = threading.Lock()

_scan_gate_busy = False

def filter_delivered_findings(findings: list, baseline_branch: str = "",
                              cache: dict | None = None) -> list:
    from src.domains.runtime.issue_closed_autoclose import (
        classify_issue_delivery,
        resolve_delivery_baseline_branch,
        DELIVERY_STATUS_DELIVERED,
        DELIVERY_STATUS_UNKNOWN,
    )

    if not findings:
        return findings
    cache = cache if cache is not None else {}
    prs_by_repo: dict = {}

    def _prs(repo_key: str):
        if repo_key not in prs_by_repo:
            try:
                from src.domains.runtime.issues_center import _pr_vcs_client
                client = _pr_vcs_client(repo_key)
                prs_by_repo[repo_key] = client.list_prs(state="all") if client else None
            except Exception as e:
                log.warning(f"[patrol] delivery pr query failed {repo_key}: {e}")
                prs_by_repo[repo_key] = None
        return prs_by_repo[repo_key]

    kept = []
    baseline_cache: dict = {}
    for f in findings:
        repo_key = f.get("repo_key") or ""
        issue_id = f.get("issue_id") or ""
        bck = (repo_key, issue_id)
        if bck not in baseline_cache:
            baseline_cache[bck] = resolve_delivery_baseline_branch(
                repo_key, issue_id, explicit=baseline_branch)
        baseline = baseline_cache[bck]
        if not baseline:
            kept.append(f)
            continue
        key = (repo_key, str(issue_id).strip())
        if key not in cache:
            try:
                cache[key] = classify_issue_delivery(
                    repo_key, issue_id, baseline, prs=_prs(repo_key)).get("status")
            except Exception as e:
                log.warning(f"[patrol] delivery classify failed "
                            f"{repo_key}/{issue_id}: {e}")
                cache[key] = DELIVERY_STATUS_UNKNOWN
        if cache[key] == DELIVERY_STATUS_DELIVERED:
            log.info(f"[patrol] skip stalled finding: delivered "
                     f"repo={repo_key} issue={issue_id}")
            continue
        kept.append(f)
    return kept


def run_patrol_once(mode: str = "") -> dict:
    global _scan_gate_busy
    with _scan_gate_lock:
        if _scan_gate_busy:
            raise PatrolScanInProgress("patrol scan already in flight")
        _scan_gate_busy = True
    try:
        return _run_patrol_once_inner(mode)
    finally:
        with _scan_gate_lock:
            _scan_gate_busy = False

def _run_patrol_once_inner(mode: str) -> dict:
    t0 = time.time()
    mode = mode or patrol_runtime_config()["lookback_mode"]
    if mode == "audit":
        cutoff = ""
    else:
        days = _LOOKBACK_RUNTIME_DAYS
        cutoff = datetime.fromtimestamp(
            time.time() - days * 86400, tz=timezone.utc).isoformat()
    probe_timings: dict = {}
    if not _scan_probe_has_candidates(cutoff, probe_timings):
        duration_ms = int((time.time() - t0) * 1000)
        log.info(f"[patrol] scan short-circuited: zero candidates "
                 f"(probes=5 constant, 0 row-level queries); "
                 f"duration={duration_ms}ms phases=[{_fmt_scan_timings(probe_timings)}]")
        if duration_ms > _SLOW_SCAN_WARN_MS:
            log.warning(f"[patrol] slow scan: duration={duration_ms}ms > "
                        f"{_SLOW_SCAN_WARN_MS}ms threshold (candidates=0, "
                        f"short-circuited); check patrol probe indexes "
                        f"(idx_events_type_status_seq / idx_tasks_status_completed_id); "
                        f"phases=[{_fmt_scan_timings(probe_timings)}]")
        return {"broken": 0, "zombie": 0, "stalled": 0, "inserted": 0,
                "purged": 0, "duration_ms": duration_ms}
    phase_timings: dict = dict(probe_timings)

    def _timed(label: str, fn, *args):
        started = time.time()
        try:
            return fn(*args)
        finally:
            phase_timings[label] = int((time.time() - started) * 1000)

    known = _timed("known_set", _known_task_ids)
    known_episodes = _timed("known_episodes", _known_episodes)
    prefiltered = _timed("broken.prefilter", _prefilter_completed_tasks,
                         cutoff, known, known_episodes)
    evidence = _timed("broken.prefetch", _build_evidence, prefiltered)
    broken = _timed("broken_chain", lambda: detect_broken_chains(
        cutoff, known, timings=phase_timings, known_episodes=known_episodes,
        prefiltered=prefiltered, evidence=evidence))
    zombies = _timed("zombie", detect_zombies, known)
    dispatch_stalled = _timed("dispatch_stalled", detect_dispatch_stalled, cutoff, known)
    no_handoff = _timed("no_handoff", lambda: detect_no_handoff_tasks(
        cutoff, known, timings=phase_timings, known_episodes=known_episodes,
        prefiltered=prefiltered, evidence=evidence))
    _delivery_cache: dict = {}
    broken = filter_delivered_findings(broken, cache=_delivery_cache)
    no_handoff = filter_delivered_findings(no_handoff, cache=_delivery_cache)
    zombies = filter_delivered_findings(zombies, cache=_delivery_cache)
    dispatch_stalled = filter_delivered_findings(dispatch_stalled, cache=_delivery_cache)
    stalled = derive_stalled_issues(broken) + dispatch_stalled
    inserted = _timed("insert", insert_findings_batch, broken + no_handoff + zombies + stalled)
    purged = _timed("purge", cleanup_terminal_findings)
    try:
        _new_broken = [f for f in (broken + no_handoff)
                       if (f.get("kind"), f.get("task_id")) not in known]
        _timed("handoff_notify", notify_handoff_findings, _new_broken)
    except Exception as e:
        log.warning(f"[patrol] handoff notify skipped: {e}")
    try:
        _timed("stalled_user_notify", notify_patrol_findings,
               broken + no_handoff + dispatch_stalled, known, known_episodes)
    except Exception as e:
        log.warning(f"[patrol] stalled user notify skipped: {e}")
    duration_ms = int((time.time() - t0) * 1000)
    log.info(f"[patrol] scan done: broken={len(broken)} zombie={len(zombies)} "
             f"stalled={len(stalled)} dispatch_stalled={len(dispatch_stalled)} "
             f"inserted={inserted} purged={purged} duration={duration_ms}ms "
             f"phases=[{_fmt_scan_timings(phase_timings)}]")
    if duration_ms > _SLOW_SCAN_WARN_MS:
        log.warning(f"[patrol] slow scan: duration={duration_ms}ms > "
                    f"{_SLOW_SCAN_WARN_MS}ms threshold (candidates={len(broken) + len(zombies)}); "
                    f"check S31 known-set short-circuit and event/task indexes")
        log.warning(f"[patrol] slow scan phases: duration={duration_ms}ms "
                    f"[{_fmt_scan_timings(phase_timings)}]")
        for _sample in _slow_scan_explain_samples():
            log.warning(f"[patrol] slow scan sample: {_sample}")
    return {"broken": len(broken), "zombie": len(zombies), "stalled": len(stalled),
            "inserted": inserted, "purged": purged, "duration_ms": duration_ms}

async def patrol_loop():
    _seed_meta_from_file()
    rc = patrol_runtime_config()
    log.info(f"Patrol loop started (interval={rc['interval_seconds']}s, "
             f"confirm={rc['confirm_minutes']}min, mode={rc['lookback_mode']}, "
             f"scan={rc['scan_enabled']}, compensate={rc['compensate_enabled']}; "
             f"真源=DB meta，每周期重读)")
    backoff = 10
    while True:
        try:
            rc = patrol_runtime_config()
            if claim_patrol_leader(_hostname(), rc["interval_seconds"]):
                try:
                    from src.api.patrol_compensate import reclaim_stale_claimings
                    await asyncio.to_thread(reclaim_stale_claimings)
                except Exception as e:
                    log.warning(f"[patrol] claiming recycle failed: {e}")
                try:
                    from src.domains.runtime.issues_center import (
                        reconcile_done_stage_inconsistency)
                    _healed = await asyncio.to_thread(reconcile_done_stage_inconsistency)
                    if _healed:
                        log.info(f"[patrol] done-stage reconcile: healed {_healed}")
                except Exception as e:
                    log.warning(f"[patrol] done-stage reconcile failed: {e}")
                if rc["compensate_enabled"]:
                    try:
                        from src.api.patrol_compensate import compensate_open_findings
                        counts = await compensate_open_findings()
                        if counts:
                            log.info(f"[patrol] compensate round: {counts}")
                    except Exception as e:
                        log.warning(f"[patrol] compensate round failed: {e}")
                try:
                    from src.domains.runtime.pipeline.event_pipeline import reconcile_queued_a2a
                    _drained = await asyncio.to_thread(reconcile_queued_a2a)
                    if _drained:
                        log.info(f"[patrol] a2a queue reconcile: dispatched {len(_drained)}")
                except Exception as e:
                    log.warning(f"[patrol] a2a queue reconcile failed: {e}")
                if rc["scan_enabled"]:
                    try:
                        await asyncio.to_thread(run_patrol_once)
                    except PatrolScanInProgress:
                        log.info("[patrol] auto scan skipped: manual scan in flight")
            await asyncio.sleep(rc["interval_seconds"])
            backoff = 10
        except asyncio.CancelledError:
            log.info("Patrol loop cancelled")
            return
        except Exception as e:
            log.warning(f"[patrol] loop error, backoff {backoff}s: {e}")
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                return
            backoff = min(backoff * 2, 300)

def _hostname() -> str:
    import socket
    try:
        return f"{socket.gethostname()}#{os.getpid()}"
    except Exception:
        return f"unknown#{os.getpid()}"

from src.domains.runtime.vcs.api_client import _native_issue_number
