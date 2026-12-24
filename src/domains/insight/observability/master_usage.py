from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)


class MasterRun:

    def __init__(self, run_kind: str, run_id: str, engine: str, cwd: str = "",
                 session_id: str = "", attr: Optional[Dict[str, Any]] = None,
                 source: str = ""):
        self.run_kind = (run_kind or "").strip().lower()
        self.run_id = (run_id or "").strip()
        self.engine = (engine or "").strip().lower()
        self.cwd = cwd or ""
        self.session_id = session_id or ""
        self.attr = dict(attr or {})
        self.source = (source or "").strip()
        self._collector = None
        self._started = False
        self._done = False

    def _new_collector(self):
        from src.domains.runtime.public import UsageCollector
        return UsageCollector(self.engine, cwd=self.cwd, session_id=self.session_id)

    def start(self) -> None:
        if not self.run_id or not self.engine:
            return
        try:
            self._collector = self._new_collector()
            self._collector.start()
            self._started = True
        except Exception as e:
            log.warning(f"master usage: start failed run={self.run_kind}:{self.run_id}: {e}")
            self._collector = None

    def feed(self, evt_type: str, data: Any) -> None:
        if not self._collector:
            return
        try:
            self._collector.feed(evt_type, data)
        except Exception:
            pass

    def finish(self, session_id: str = "") -> int:
        if self._done or not self._started or not self._collector:
            return 0
        self._done = True
        sid = session_id or self.session_id or ""
        try:
            usages = self._collector.finish(session_id=sid)
            from src.domains.runtime.public import usage_retry_engine

            if not usages and usage_retry_engine(self.engine):
                time.sleep(1.0)
                usages = self._collector.finish(session_id=sid)
            if not usages:
                return 0
            return self._write(usages)
        except Exception as e:
            log.warning(f"master usage: finish failed run={self.run_kind}:{self.run_id}: {e}")
            return 0

    def _write(self, usages: List[Dict[str, Any]]) -> int:
        from src.domains.insight.observability import llm_usage as lu
        from src.domains.runtime.public import _usage_payload

        n = 0
        for u in usages:
            payload = _usage_payload(u, self.engine)
            src = self.source or str(payload.get("source") or "") or self.engine or "master"
            _tid = self.run_id if self.run_kind == "task" else ""
            n += lu.record_usage(_tid, [payload], source=src, run_kind=self.run_kind,
                                 run_id=self.run_id, attr=self.attr)
        if n:
            log.info(f"master usage: run_kind={self.run_kind} run={self.run_id} "
                     f"engine={self.engine} rows={n}")
        return n


def for_task(task_id: str, engine: str, cwd: str = "", session_id: str = "", *,
             seq: Any = "", repo_key: str = "", agent_type: str = "", user_id: str = "",
             engine_id: int = 0, kind_fallback: str = "devops", source: str = "") -> "MasterRun":
    attr = {"repo_key": repo_key, "agent_type": agent_type,
            "user_id": str(user_id or 0), "engine_id": int(engine_id or 0)}
    if task_id:
        return MasterRun("task", str(task_id), engine, cwd=cwd, session_id=session_id,
                         source=source, attr=attr)
    _rid = f"{kind_fallback}:{seq or new_run_id(kind_fallback)}"
    return MasterRun(kind_fallback, _rid, engine, cwd=cwd, session_id=session_id, source=source,
                     attr=attr)


def new_run_id(prefix: str) -> str:
    import uuid
    return f"{prefix}:{uuid.uuid4().hex[:12]}"


def wrap_generator(run_kind: str, run_id: str, engine: str, gen, *, cwd: str = "",
                   session_id: str = "", attr: Optional[Dict[str, Any]] = None,
                   source: str = ""):
    mu = MasterRun(run_kind, run_id, engine, cwd=cwd, session_id=session_id,
                   attr=attr, source=source)
    mu.start()
    try:
        for item in gen:
            try:
                evt_type, data = item
            except Exception:
                yield item
                continue
            mu.feed(evt_type, data)
            yield item
    finally:
        mu.finish()
