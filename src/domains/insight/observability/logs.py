
from __future__ import annotations

import hashlib

import json

import os

import queue

import re

import threading

import time

from datetime import datetime, timedelta, timezone

from typing import Any, Dict, List, Optional, Tuple

from src.kernel.config import log
from src.domains.insight.observability.redact_refs import (
    is_reference_or_placeholder,
    is_uncertain_reference,
)

RETENTION_DAYS = 14

CLEANUP_INTERVAL_SEC = 3600

MAX_LIMIT = 500

DEFAULT_LIMIT = 100

_DB_LOG_ENABLED = os.environ.get("OBS_LOG_DB", "1").strip() not in ("0", "false", "no")

_LEVELS = ("WARNING", "ERROR", "CRITICAL")

_TOKEN_RES = [
    re.compile(r"\b(grape_|gcw_|rta_|tk_|ghp_|glpat-)[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*[\"']?"
               r"(?P<value>\$\([^()\n]*\)|`[^`\n]*`|[^\s\"',;]+)"),
    re.compile(r"://([^:/\s]+):(?P<value>[^@/\s]+)@"),
    re.compile(r"(?i)(authorization:\s*(?:bearer|token)\s+)"
               r"(?P<value>\$\{[^}\n]*\}|<[^>\n]*>|\$\([^()\n]*\)|`[^`\n]*`"
               r"|[^" + _VALUE_END + r"]+)"),
]


def _is_sensitive_key(ident: str) -> bool:
    """标识符是否凭据 key（`-` 与 `_` 视为同一分隔符后整标识符等值，`X-` 头取其后缀）。"""
    key = ident.lower().replace("-", "_")
    if key in _SENSITIVE_KEYS:
        return True
    return key.startswith(_HEADER_PREFIX) and key[len(_HEADER_PREFIX):] in _SENSITIVE_KEYS


_UNCERTAIN_MARKER = " <redacted?>"


def _mask_keep_reference(pattern, masker, text, uncertain_lines):

    def _repl(m):
        if interest is not None and not interest(m):
            return m.group(0)
        value = m.groupdict().get("value")
        if value is not None:
            if is_reference_or_placeholder(value):
                return m.group(0)
            if is_uncertain_reference(value):
                uncertain_lines.add(text.count("\n", 0, m.start()))
                return m.group(0)
        return masker(m)

    return pattern.sub(_repl, text)


def _mark_uncertain(text, uncertain_lines):
    if not uncertain_lines:
        return text
    lines = text.split("\n")
    for idx in sorted(uncertain_lines):
        if 0 <= idx < len(lines) and _UNCERTAIN_MARKER.strip() not in lines[idx]:
            lines[idx] = lines[idx].rstrip() + _UNCERTAIN_MARKER
    return "\n".join(lines)


def redact(text: str) -> str:
    if not text:
        return ""
    s = str(text)
    uncertain_lines = set()
    s = _TOKEN_RES[0].sub(lambda m: m.group(1) + "***", s)
    s = _mask_keep_reference(_TOKEN_RES[1],
                             lambda m: f"{m.group('key')}{m.group('sep')}***",
                             s, uncertain_lines,
                             interest=lambda m: _is_sensitive_key(m.group("key")))
    s = _mask_keep_reference(_TOKEN_RES[2], lambda m: f"://{m.group(1)}:***@", s, uncertain_lines)
    s = _mask_keep_reference(_TOKEN_RES[3], lambda m: m.group(1) + "***", s, uncertain_lines)
    s = _mark_uncertain(s, uncertain_lines)
    return s[:4000]

def _dedup_key(source: str, ts: str, level: str, component: str, task_id: str, msg: str) -> str:
    raw = f"{source}|{ts}|{level}|{component}|{task_id}|{msg}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:24]

_TASK_RE = re.compile(r"\[task\s+(t_[0-9a-fA-F]{6,})\]")

# 现网 worker 行不只用 `[task t_x]`：ACP/hermes 侧是 `(seq=N task_id=t_x ...)`，
# 引擎起停行是 `task=t_x`。少认一种，任务号就进不了结构化列、`--task_id` 恒返 0。
_TASK_RES = (
    _TASK_RE,
    re.compile(r"\btask_id[=:]\s*[\"']?(t_[0-9a-fA-F]{6,})"),
    re.compile(r"\btask[=:]\s*[\"']?(t_[0-9a-fA-F]{6,})"),
)

# 裸 `runtime=` 在现网日志里既指引擎主键（`claim_by_tag: runtime=17590 ...`、`Task enqueued: ... runtime=1(<实例名>)`），
# 也指版本号/耗时（`runtime=3.12`、`runtime: 1.5s`）。带小数或时间单位的数字不是主键：
# 落进 runtime_id 列会让 `?runtime_id=` 误命中，心跳里还会压掉 `engine:<实例名>` 解析出的主键。
_RUNTIME_RE = re.compile(
    r"\b(?:runtime_id|engine_id|runtime)[=:]\s*(\d{1,10})(?![\d.])"
    r"(?!\s*(?:us|µs|ns|ms|s|sec|secs|second|seconds|min|mins|minute|minutes"
    r"|h|hr|hrs|hour|hours|d|day|days)\b)",
    re.IGNORECASE,
)

def extract_context(msg: str) -> Tuple[str, str]:
    if not msg:
        return "", ""
    task_id = ""
    for rx in _TASK_RES:
        m = rx.search(msg)
        if m:
            task_id = m.group(1)
            break
    repo_key = ""
    m2 = re.search(r"repo:((?:gitcode|github):)?([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)", msg)
    if m2:
        repo_key = (m2.group(1) or "gitcode:") + m2.group(2)
    return task_id, repo_key


def extract_runtime_id(msg: str) -> int:
    """从日志正文里抽引擎 id（`runtime_id=` / `engine_id=` / 裸 `runtime=` 的数字形态）；抽不到返回 0。"""
    if not msg:
        return 0
    m = _RUNTIME_RE.search(msg)
    if not m:
        return 0
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return 0

def ingest(records: List[Dict[str, Any]], default_source: str = "master") -> int:
    if not records:
        return 0
    from src.kernel.session_manager import _is_mysql_backend
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    rows: List[Tuple[Any, ...]] = []
    seen = set()
    for r in records:
        lvl = str(r.get("level") or "").strip().upper()
        if lvl not in _LEVELS:
            continue
        msg = redact(r.get("msg") or r.get("message") or "")
        if not msg.strip():
            continue
        ts = str(r.get("ts") or "").strip()
        if ts:
            try:
                from src.kernel.time_utils import normalize_event_time
                _n = normalize_event_time(ts)
                ts = _n if isinstance(_n, str) and _n else ts
            except Exception:
                pass
        else:
            ts = datetime.now(timezone.utc).isoformat()
        src = str(r.get("source") or default_source)
        comp = str(r.get("component") or "")[:64]
        task_id = str(r.get("task_id") or "")
        repo_key = str(r.get("repo_key") or "")
        if not task_id or not repo_key:
            _t, _rk = extract_context(msg)
            task_id = task_id or _t
            repo_key = repo_key or _rk
        try:
            runtime_id = int(r.get("runtime_id") or 0)
        except (TypeError, ValueError):
            runtime_id = 0
        if not runtime_id:                              # 正文里带 engine_id=/runtime_id= 就补上
            runtime_id = extract_runtime_id(msg)
        key = _dedup_key(src, ts, lvl, comp, task_id, msg)
        if key in seen:
            continue
        seen.add(key)
        extra = r.get("extra")
        if extra is not None and not isinstance(extra, str):
            try:
                extra = json.dumps(extra, ensure_ascii=False)[:4000]
            except Exception:
                extra = ""
        rows.append((key, ts, lvl, comp, src, str(r.get("trace_id") or ""), task_id,
                     repo_key, runtime_id, msg[:1024], extra or ""))

    if not rows:
        return 0
    ins = ("INSERT INTO obs_log (dedup_key, ts, level, component, source, trace_id, task_id,"
           " repo_key, runtime_id, msg, extra_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)")
    if _is_mysql_backend():
        ins = ins.replace("INSERT INTO", "INSERT IGNORE INTO")
    else:
        ins = ins.replace("INSERT INTO", "INSERT OR IGNORE INTO")
    n = 0
    try:
        with db_lock:
            c = db.cursor()
            for row in rows:
                try:
                    c.execute(ins, row)
                    n += int(c.rowcount if c.rowcount is not None else 1)
                except Exception:
                    pass
            db.commit()
    except Exception as e:
        log.warning(f"obs_log ingest failed ({len(rows)} rows): {e}")
        return 0
    return n

class ObsLogHandler:

    def __init__(self, maxsize: int = 2000) -> None:
        self.q: "queue.Queue" = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.written = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread:
            return
        self._thread = threading.Thread(target=self._run, name="obs-log-writer", daemon=True)
        self._thread.start()

    def emit_record(self, level: str, component: str, msg: str,
                    repo_key: str = "", task_id: str = "", trace_id: str = "",
                    runtime_id: int = 0, ts: str = "", extra: Any = None) -> None:
        lvl = (level or "").upper()
        if lvl not in _LEVELS:
            return
        rec = {"ts": ts or datetime.now(timezone.utc).isoformat(), "level": lvl,
               "component": component, "source": "master", "msg": msg,
               "repo_key": repo_key, "task_id": task_id, "trace_id": trace_id,
               "runtime_id": int(runtime_id or 0), "extra": extra}
        try:
            self.q.put_nowait(rec)
        except queue.Full:
            self.dropped += 1

    def _run(self) -> None:
        batch: List[Dict[str, Any]] = []
        while not self._stop.is_set():
            try:
                rec = self.q.get(timeout=1.0)
                batch.append(rec)
                while len(batch) < 100:
                    try:
                        batch.append(self.q.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                pass
            if batch:
                try:
                    self.written += ingest(batch, default_source="master")
                except Exception:
                    pass
                batch = []

    def stats(self) -> Dict[str, int]:
        return {"queued": self.q.qsize(), "written": self.written, "dropped": self.dropped}

_handler: Optional[ObsLogHandler] = None

def get_handler() -> ObsLogHandler:
    global _handler
    if _handler is None:
        _handler = ObsLogHandler()
    return _handler

class _LoggingBridge:

    def __init__(self) -> None:
        import logging as _logging

        class _H(_logging.Handler):
            def emit(_self, record):
                try:
                    if record.levelno < _logging.WARNING:
                        return
                    h = get_handler()
                    h.emit_record(
                        level=record.levelname,
                        component=str(getattr(record, "component", "") or record.name or ""),
                        msg=record.getMessage(),
                        repo_key=str(getattr(record, "repo_key", "") or ""),
                        task_id=str(getattr(record, "task_id", "") or ""),
                        trace_id=str(getattr(record, "trace_id", "") or ""),
                        runtime_id=int(getattr(record, "runtime_id", 0) or 0),
                    )
                except Exception:
                    return

        self.handler = _H()

    def attach(self) -> None:
        import logging as _logging
        root = _logging.getLogger()
        for h in root.handlers:
            if getattr(h, "_obs_log_bridge", False):
                return
        self.handler._obs_log_bridge = True
        root.addHandler(self.handler)

def install_master_logging() -> Dict[str, Any]:
    if not _DB_LOG_ENABLED:
        return {"enabled": False, "reason": "OBS_LOG_DB=0"}
    h = get_handler()
    h.start()
    _LoggingBridge().attach()
    return {"enabled": True, "queue": h.q.maxsize}

def _visible_repo_keys(user: Dict[str, Any]) -> List[str]:
    from src.domains.insight.observability.overview import visible_repo_keys
    return visible_repo_keys(user)

def query(user: Dict[str, Any], level: str = "", source: str = "", repo: str = "",
          task_id: str = "", trace_id: str = "", q: str = "", since: str = "",
          until: str = "", limit: int = DEFAULT_LIMIT, offset: int = 0) -> Dict[str, Any]:
    from src.domains.insight.observability.overview import RepoNotVisible
    from src.domains.insight.observability.time_window import resolve_window
    from src.kernel.repo_key import to_repo_key
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    since, until = resolve_window(since, until)
    visible = set(_visible_repo_keys(user))
    if repo:
        want = set(repo_key_candidates(to_repo_key(repo)))
        hit = sorted(want & visible)
        if not hit:
            raise RepoNotVisible(repo)
        visible = set(hit)
    if not visible:
        return {"total": 0, "items": [], "facets": {"levels": {}, "sources": []},
                "since": since, "until": until, "scoped_repos": 0,
                "untagged": False,
                "field_coverage": {"task_id": {"filled": 0, "total": 0, "ratio": 0.0},
                                   "runtime_id": {"filled": 0, "total": 0, "ratio": 0.0}}}


    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, int(offset or 0))
    ph = ",".join("?" * len(visible))
    # 条件以 (sql, params) 成对建模：一个条件可承载多个参数（repo_key IN 一项即 N 个），
    # coverage / untagged 要整条剔除 task_id 条件，成对建模才剔得准（见 _scope_where_params）。
    conds: List[_Cond] = [(f"repo_key IN ({ph})", tuple(sorted(visible)))]
    task_cond_idx: Optional[int] = None
    if level:
        lv = level.strip().upper()
        if lv in ("WARNING", "ERROR", "CRITICAL"):
            conds.append(("level=?", (lv,)))
    if source:
        conds.append(("source=?", (source,)))
    if task_id:
        task_cond_idx = len(conds)
        conds.append(("task_id=?", (task_id,)))
    if runtime_id:
        conds.append(("runtime_id=?", (int(runtime_id),)))

    if trace_id:
        conds.append(("trace_id=?", (trace_id,)))
    if q:
        conds.append(("msg LIKE ?", (f"%{q}%",)))
    if since:
        conds.append(("ts >= ?", (since,)))
    if until:
        conds.append(("ts <= ?", (until,)))
    where = [sql for sql, _ in conds]
    params: List[Any] = [p for _, ps in conds for p in ps]
    wsql = " AND ".join(where)

    items: List[Dict[str, Any]] = []
    total = 0
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT COUNT(*) FROM obs_log WHERE {wsql}", tuple(params))
            total = int(c.fetchone()[0])
            c.execute(
                "SELECT id, ts, level, component, source, trace_id, task_id, repo_key, runtime_id, msg"
                f" FROM obs_log WHERE {wsql} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                tuple(params + [limit, offset]))
            cols = [d[0] for d in c.description]
            for r in c.fetchall():
                d = dict(zip(cols, r))
                d["msg"] = redact(d.get("msg") or "")
                items.append(d)
    except Exception as e:
        log.warning(f"obs_log query failed: {e}")

    facets = {"levels": {}, "sources": []}
    try:
        with db_lock:
            c = db.cursor()
            c.execute(f"SELECT level, COUNT(*) FROM obs_log WHERE {wsql} GROUP BY level", tuple(params))
            facets["levels"] = {r[0]: int(r[1]) for r in c.fetchall()}
            c.execute(f"SELECT DISTINCT source FROM obs_log WHERE {wsql} LIMIT 50", tuple(params))
            facets["sources"] = sorted([r[0] for r in c.fetchall() if r[0]])
    except Exception:
        pass

    field_coverage = _field_coverage(db, db_lock, conds, task_cond_idx)
    untagged = False
    if task_id and total == 0:
        untagged = not _any_tagged_rows(db, db_lock, conds, task_cond_idx)

    return {"total": total, "items": items, "facets": facets,
            "limit": limit, "offset": offset, "scoped_repos": len(visible),
            "since": since, "until": until,
            "untagged": untagged, "field_coverage": field_coverage}


def _scope_where_params(conds: List[_Cond],
                        task_cond_idx: Optional[int] = None) -> Tuple[List[str], List[Any]]:
    """去掉 task_id 过滤条件后的 where/params（coverage 与未打标判定共用同一范围口径）。

    条件按 (sql, params) 成对承载：一个条件可对应多个参数（`repo_key IN (?,…)` 一项
    即 N 个），剔除该条件时参数随之整段剔除，故不存在 where 下标与 params 下标错位
    ——多可见仓库时范围口径与 where 写法一致收窄。

    field_coverage 描述的是「范围内打标填充率」：带 task_id 过滤时行集恒等于该
    task 的行，覆盖率恒 100%/0%，没有信息量——口径与全量查询一致才有意义
    （保留 repo/level/source/trace_id/关键字/时间窗，仅剔除 task_id 等值条件）。
    """
    scoped = conds if task_cond_idx is None else [
        c for i, c in enumerate(conds) if i != task_cond_idx]
    return [sql for sql, _ in scoped], [p for _, ps in scoped for p in ps]


def _field_coverage(db, db_lock, conds: List[_Cond],
                    task_cond_idx: Optional[int] = None) -> Dict[str, Any]:
    """可见范围内 task_id / runtime_id 的填充率（同一 where 除去 task_id 过滤，不含分页）。

    聚合失败按全零返回（可观测字段缺数字比缺字段更糟）；行数口径即范围内全量，故不设限。
    """
    zero = {"task_id": {"filled": 0, "total": 0, "ratio": 0.0},
            "runtime_id": {"filled": 0, "total": 0, "ratio": 0.0}}
    scope_where, scope_params = _scope_where_params(conds, task_cond_idx)
    if not scope_where:
        return zero
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT COUNT(*),"
                f" SUM(CASE WHEN task_id != '' THEN 1 ELSE 0 END),"
                f" SUM(CASE WHEN runtime_id != 0 THEN 1 ELSE 0 END)"
                f" FROM obs_log WHERE {' AND '.join(scope_where)}", tuple(scope_params))
            row = c.fetchone()
        total = int(row[0] or 0)
        if not total:
            return zero
        task_filled = int(row[1] or 0)
        rt_filled = int(row[2] or 0)
        return {"task_id": {"filled": task_filled, "total": total,
                            "ratio": round(task_filled / total, 4)},
                "runtime_id": {"filled": rt_filled, "total": total,
                               "ratio": round(rt_filled / total, 4)}}
    except Exception as e:
        log.warning(f"obs_log field coverage failed: {e}")
        return zero


def _any_tagged_rows(db, db_lock, conds: List[_Cond],
                     task_cond_idx: Optional[int] = None) -> bool:
    """可见范围内（去掉 task_id 条件）是否存在 task_id 非空的行。

    存在 → 查的 task 确实无日志（无匹配）；不存在 → 范围内尚未打标（untagged）。
    探测失败按 False 返回（→ untagged=False），与「无匹配」不可区分——刻意取舍：
    探测异常时宁让空集合按更保守的「无匹配」解读，也不把故障放大成「全量未
    打标」的诊断误导（与 _field_coverage 失败按全零返回同口径）。
    """
    scope_where, scope_params = _scope_where_params(conds, task_cond_idx)
    if not scope_where:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM obs_log WHERE {' AND '.join(scope_where)} AND task_id != '' LIMIT 1",
                tuple(scope_params))
            return c.fetchone() is not None
    except Exception as e:
        log.warning(f"obs_log untagged probe failed: {e}")
        return False

_last_cleanup = 0.0

def cleanup(days: int = RETENTION_DAYS) -> int:
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("insight")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM obs_log WHERE ts < ?", (cutoff,))
            n = int(c.rowcount or 0)
            db.commit()
        return n
    except Exception as e:
        log.warning(f"obs_log cleanup failed: {e}")
        return 0

def maybe_cleanup(interval: int = CLEANUP_INTERVAL_SEC) -> int:
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < interval:
        return 0
    _last_cleanup = now
    return cleanup()

from src.kernel.repo_key import repo_key_candidates
