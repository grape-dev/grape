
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
               r"(?P<value>\$\([^()\n]*\)|`[^`\n]*`|\S+)"),
]

_UNCERTAIN_MARKER = " <redacted?>"


def _mask_keep_reference(pattern, masker, text, uncertain_lines):

    def _repl(m):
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
    s = _mask_keep_reference(_TOKEN_RES[1], lambda m: f"{m.group(1)}=***", s, uncertain_lines)
    s = _mask_keep_reference(_TOKEN_RES[2], lambda m: f"://{m.group(1)}:***@", s, uncertain_lines)
    s = _mask_keep_reference(_TOKEN_RES[3], lambda m: m.group(1) + "***", s, uncertain_lines)
    s = _mark_uncertain(s, uncertain_lines)
    return s[:4000]

def _dedup_key(source: str, ts: str, level: str, component: str, task_id: str, msg: str) -> str:
    raw = f"{source}|{ts}|{level}|{component}|{task_id}|{msg}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:24]

_TASK_RE = re.compile(r"\[task\s+(t_[0-9a-fA-F]{6,})\]")

def extract_context(msg: str) -> Tuple[str, str]:
    if not msg:
        return "", ""
    task_id = ""
    m = _TASK_RE.search(msg)
    if m:
        task_id = m.group(1)
    repo_key = ""
    m2 = re.search(r"repo:((?:gitcode|github):)?([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)", msg)
    if m2:
        repo_key = (m2.group(1) or "gitcode:") + m2.group(2)
    return task_id, repo_key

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
                    ts: str = "", extra: Any = None) -> None:
        lvl = (level or "").upper()
        if lvl not in _LEVELS:
            return
        rec = {"ts": ts or datetime.now(timezone.utc).isoformat(), "level": lvl,
               "component": component, "source": "master", "msg": msg,
               "repo_key": repo_key, "task_id": task_id, "trace_id": trace_id, "extra": extra}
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
                "since": since, "until": until, "scoped_repos": 0}

    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, int(offset or 0))
    ph = ",".join("?" * len(visible))
    where = [f"repo_key IN ({ph})"]
    params: List[Any] = sorted(visible)
    if level:
        lv = level.strip().upper()
        if lv in ("WARNING", "ERROR", "CRITICAL"):
            where.append("level=?")
            params.append(lv)
    if source:
        where.append("source=?")
        params.append(source)
    if task_id:
        where.append("task_id=?")
        params.append(task_id)
    if trace_id:
        where.append("trace_id=?")
        params.append(trace_id)
    if q:
        where.append("msg LIKE ?")
        params.append(f"%{q}%")
    if since:
        where.append("ts >= ?")
        params.append(since)
    if until:
        where.append("ts <= ?")
        params.append(until)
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
    return {"total": total, "items": items, "facets": facets,
            "limit": limit, "offset": offset, "scoped_repos": len(visible),
            "since": since, "until": until}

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
