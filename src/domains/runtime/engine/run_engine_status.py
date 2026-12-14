"""Engine lifecycle state on the run record (Issue #4827).

A run's ``run.json`` keeps ``status=running`` after its engine subprocess dies
(OOM, kill, service restart). The record then has no pusher, so a controller
that only polls ``run.status`` waits for a terminal state that never arrives
while the stage artifacts may already be on disk.

This module gives the run record an explicit engine lifecycle and derives from
it the two questions a downstream controller actually asks:

- ``can_chain``: the artifacts are on disk and valid, so chain the next stage;
- ``needs_rerun``: the engine is gone and no usable artifacts exist, so rerun.

``artifacts_landed`` is authoritative when the exit hook wrote it. When it is
absent (SIGKILL / service restart give the engine no chance to write it), the
flag is derived from the stage ``meta.json`` through ``read_stage_status`` /
``chain_all_success``; with no run directory available the answer stays
``unknown`` instead of being defaulted to ``False`` — a dead engine after
``01_clean`` landed must not read as "rerun".

The run/stage files (``run.json``, stage ``meta.json``) and the
``GET /api/vod/runs/{id}`` route are produced by the task runtime (vod
service), not by this repository. This module is the shared implementation the
runtime wires in; see ``docs/issue-4827/integration.md``.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from src.domains.runtime.engine.run_result_ingest import (
    SUCCESS,
    chain_all_success,
    is_safe_run_id,
    read_stage_status,
)
from src.domains.runtime.engine.run_stage_meta import (
    atomic_write_json,
    file_lock,
    now_iso,
    read_json,
)

log = logging.getLogger("devops-bot")

__all__ = [
    "ENGINE_EXITED",
    "ENGINE_FAILED",
    "ENGINE_KNOWN_STATUSES",
    "ENGINE_RUNNING",
    "ENGINE_TERMINAL_STATUSES",
    "ENGINE_UNKNOWN",
    "FIELD_ARTIFACTS_LANDED",
    "FIELD_CAN_CHAIN",
    "FIELD_ENGINE_PID",
    "FIELD_ENGINE_REASON",
    "FIELD_ENGINE_STARTED_AT",
    "FIELD_ENGINE_STATUS",
    "FIELD_ENGINE_TASK_ID",
    "FIELD_EXIT_AT",
    "FIELD_EXIT_CODE",
    "FIELD_NEEDS_RERUN",
    "REASON_ARTIFACTS_LANDED",
    "REASON_ARTIFACTS_MISSING",
    "REASON_ARTIFACTS_UNKNOWN",
    "REASON_ENGINE_LOST",
    "REASON_ENGINE_RUNNING",
    "REASON_STATUS_UNKNOWN",
    "RUN_RECORD_FILE",
    "RunEngineRecordFile",
    "apply_engine_exit",
    "apply_engine_started",
    "build_engine_fields",
    "derive_engine_verdict",
    "expose_engine_state",
    "mark_engine_lost",
    "normalize_engine_status",
    "pid_alive",
    "reconcile_record",
    "resolve_artifacts_landed",
    "sweep_lost_runs",
]

RUN_RECORD_FILE = "run.json"

ENGINE_RUNNING = "running"
ENGINE_FAILED = "failed"
ENGINE_EXITED = "exited"
ENGINE_UNKNOWN = "unknown"

ENGINE_KNOWN_STATUSES = frozenset(
    {ENGINE_RUNNING, ENGINE_FAILED, ENGINE_EXITED, ENGINE_UNKNOWN})
ENGINE_TERMINAL_STATUSES = frozenset({ENGINE_FAILED, ENGINE_EXITED})

FIELD_ENGINE_STATUS = "engine_status"
FIELD_ENGINE_TASK_ID = "engine_task_id"
FIELD_ENGINE_PID = "engine_pid"
FIELD_ENGINE_STARTED_AT = "engine_started_at"
FIELD_EXIT_AT = "exit_at"
FIELD_EXIT_CODE = "exit_code"
FIELD_ARTIFACTS_LANDED = "artifacts_landed"
FIELD_CAN_CHAIN = "can_chain"
FIELD_NEEDS_RERUN = "needs_rerun"
FIELD_ENGINE_REASON = "engine_reason"

REASON_ENGINE_RUNNING = "engine_running"
REASON_ENGINE_LOST = "engine_lost"
REASON_ARTIFACTS_LANDED = "artifacts_landed"
REASON_ARTIFACTS_MISSING = "artifacts_missing"
REASON_ARTIFACTS_UNKNOWN = "artifacts_unknown"
REASON_STATUS_UNKNOWN = "engine_status_unknown"

_TRUE_TEXTS = ("1", "true", "yes", "on")
_FALSE_TEXTS = ("0", "false", "no", "off")

# 进程启动时间与记录启动时间的允许偏差：同一主机两次读时钟的正常抖动远小于此值；
# 复用 pid 的新进程必然晚于记录时刻，用这一阈值把「pid 存在」误当「引擎存活」挡掉。
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：既有常量（引擎存活判定 PID 时钟偏差阈值），非本批新增
#   2. 上游约束：无——本服务自管；无 env 覆盖，改值须发版
#   3. 影响面：进程启动时间与记录启动时间的允许偏差窗口；窗口内 pid 存在视为
#      引擎存活，窗口外视为 pid 复用的新进程
#   4. 回退路径：无 env 覆盖——模块导入期常量，改值须发版
#   5. 定案证据：<undecided: 需要同一主机 PID 复用间隔与时钟抖动分布实测来收敛
#      阈值（过小→正常抖动误判引擎失联触发误重派，
#      过大→pid 复用新进程误判存活漏掉重派）>
_PID_START_SKEW_SECONDS = 120.0


def _as_record(record) -> dict:
    return dict(record) if isinstance(record, dict) else {}


def normalize_engine_status(value) -> str:
    status = str(value or "").strip().lower()
    return status if status in ENGINE_KNOWN_STATUSES else ENGINE_UNKNOWN


def _coerce_pid(value):
    if value is None or value == "":
        return None
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def _coerce_exit_code(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_optional_bool(value):
    """Return True/False, or None when the flag is absent or unrecognised."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in _TRUE_TEXTS:
        return True
    if text in _FALSE_TEXTS:
        return False
    return None


def _parse_epoch(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _process_start_epoch(pid: int):
    """Wall-clock start time of a live pid, read from /proc; None if unknown.

    ``/proc/<pid>/stat`` field 22 is start ticks since boot; adding ``btime``
    from ``/proc/stat`` gives an absolute time comparable to the recorded
    engine start. Non-Linux hosts have no /proc, so the check degrades to the
    kill(0) probe.
    """
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        return None
    try:
        btime = None
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
        if btime is None:
            return None
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fh:
            data = fh.read()
        # comm 字段可含空格/括号，最后一个 ')' 之后才是可切分的定长字段。
        tail = data[data.rfind(")") + 2:].split()
        start_ticks = int(tail[19])
        return btime + start_ticks / clk
    except (OSError, ValueError, IndexError):
        return None


def pid_alive(pid, *, started_at=None) -> bool:
    """Best-effort liveness for a recorded engine pid.

    ``os.kill(pid, 0)`` probes without signalling; ``PermissionError`` means the
    process exists but belongs to another user, so it is alive. ``ESRCH`` is the
    only proof of death. When ``started_at`` is given, a process that started
    clearly after the recorded engine start is a reused pid, not the engine, so
    it reads dead instead of masking a dead engine across a restart.
    """
    p = _coerce_pid(pid)
    if p is None:
        return False
    try:
        os.kill(p, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False

    if started_at is not None:
        recorded = _parse_epoch(started_at)
        if recorded is not None:
            proc_started = _process_start_epoch(p)
            if (proc_started is not None
                    and proc_started > recorded + _PID_START_SKEW_SECONDS):
                return False
    return True


def build_engine_fields(record) -> dict:
    """Project engine lifecycle fields from a run record with legacy defaults.

    Records written before this field set existed expose ``unknown`` and empty
    identifiers instead of raising, so old runs stay readable. ``artifacts_landed``
    stays ``None`` when absent so derive can tell "not landed" from "not known".
    """
    rec = _as_record(record)
    return {
        FIELD_ENGINE_STATUS: normalize_engine_status(rec.get(FIELD_ENGINE_STATUS)),
        FIELD_ENGINE_TASK_ID: str(rec.get(FIELD_ENGINE_TASK_ID) or ""),
        FIELD_ENGINE_PID: _coerce_pid(rec.get(FIELD_ENGINE_PID)),
        FIELD_ENGINE_STARTED_AT: str(rec.get(FIELD_ENGINE_STARTED_AT) or ""),
        FIELD_EXIT_AT: str(rec.get(FIELD_EXIT_AT) or ""),
        FIELD_EXIT_CODE: _coerce_exit_code(rec.get(FIELD_EXIT_CODE)),
        FIELD_ARTIFACTS_LANDED: _coerce_optional_bool(
            rec.get(FIELD_ARTIFACTS_LANDED)),
    }


def resolve_artifacts_landed(record, *, run_dir=None, stage=None,
                             stages=None):
    """Resolve whether this run's artifacts are on disk.

    An explicit ``artifacts_landed`` wins (the exit hook is authoritative).
    Otherwise the stage ``meta.json`` answers it: ``stage`` checks the single
    current stage through ``read_stage_status``; ``stages`` checks the whole
    chain through ``chain_all_success``. With no run directory the answer is
    ``None`` (unknown), never a defaulted ``False``.
    """
    explicit = _coerce_optional_bool(
        _as_record(record).get(FIELD_ARTIFACTS_LANDED))
    if explicit is not None:
        return explicit

    rdir = str(run_dir or "").strip()
    if not rdir or not os.path.isdir(rdir):
        return None
    stage_name = str(stage or "").strip()
    if stage_name:
        return read_stage_status(rdir, stage_name) == SUCCESS
    ordered = [str(s or "").strip() for s in (stages or ())]
    ordered = [s for s in ordered if s]
    if ordered:
        return chain_all_success(rdir, ordered)
    return None


def _verdict(can_chain: bool, needs_rerun: bool, reason: str) -> dict:
    return {
        FIELD_CAN_CHAIN: can_chain,
        FIELD_NEEDS_RERUN: needs_rerun,
        FIELD_ENGINE_REASON: reason,
    }


def derive_engine_verdict(record, *, process_alive=None, run_dir=None,
                          stage=None, stages=None) -> dict:
    """Derive ``can_chain`` / ``needs_rerun`` from the engine lifecycle.

    ``process_alive`` lets the caller supply liveness for a still-``running``
    record; ``None`` means liveness is unknown and the record stays "running"
    rather than being declared lost. A dead engine whose artifacts are landed
    keeps the run chainable — the issue's core case: ``status.json=failed``
    after ``01_clean`` landed. When the artifacts cannot be judged, the verdict
    stays unknown rather than guessing "rerun".
    """
    fields = build_engine_fields(record)
    status = fields[FIELD_ENGINE_STATUS]
    artifacts = resolve_artifacts_landed(
        record, run_dir=run_dir, stage=stage, stages=stages)

    if status == ENGINE_RUNNING:
        if process_alive is False:
            if artifacts is True:
                return _verdict(True, False, REASON_ARTIFACTS_LANDED)
            if artifacts is False:
                return _verdict(False, True, REASON_ENGINE_LOST)
            return _verdict(False, False, REASON_ARTIFACTS_UNKNOWN)
        return _verdict(False, False, REASON_ENGINE_RUNNING)

    if status in ENGINE_TERMINAL_STATUSES:
        if artifacts is True:
            return _verdict(True, False, REASON_ARTIFACTS_LANDED)
        if artifacts is False:
            return _verdict(False, True, REASON_ARTIFACTS_MISSING)
        return _verdict(False, False, REASON_ARTIFACTS_UNKNOWN)

    if artifacts is True:
        return _verdict(True, False, REASON_ARTIFACTS_LANDED)
    return _verdict(False, False, REASON_STATUS_UNKNOWN)


def expose_engine_state(record, *, process_alive=None, run_dir=None,
                        stage=None, stages=None) -> dict:
    """Return engine fields plus derived verdict for the run detail response."""
    out = build_engine_fields(record)
    out[FIELD_ARTIFACTS_LANDED] = resolve_artifacts_landed(
        record, run_dir=run_dir, stage=stage, stages=stages)
    out.update(derive_engine_verdict(
        record, process_alive=process_alive,
        run_dir=run_dir, stage=stage, stages=stages))
    return out


def apply_engine_started(record, *, engine_task_id=None, engine_pid=None,
                         now=None) -> dict:
    out = _as_record(record)
    out[FIELD_ENGINE_STATUS] = ENGINE_RUNNING
    if engine_task_id is not None:
        out[FIELD_ENGINE_TASK_ID] = str(engine_task_id)
    pid = _coerce_pid(engine_pid)
    if pid is not None:
        out[FIELD_ENGINE_PID] = pid
    out[FIELD_EXIT_AT] = ""
    out[FIELD_EXIT_CODE] = None
    out[FIELD_ENGINE_STARTED_AT] = now_iso(now)
    out[FIELD_ARTIFACTS_LANDED] = _coerce_optional_bool(
        out.get(FIELD_ARTIFACTS_LANDED))
    return out


def apply_engine_exit(record, *, status, exit_code=None, exit_at=None,
                      engine_pid=None, engine_task_id=None,
                      artifacts_landed=None) -> dict:
    """Write a terminal engine status, preserving an already-landed artifact flag.

    ``status`` must be ``failed`` or ``exited``: a live or unknown process is
    not an exit, so callers cannot accidentally write ``running`` as terminal.
    ``exit_at`` is only written when the caller observed the exit; a scan that
    merely discovers the engine gone leaves it untouched rather than stamping
    its own clock as the exit time.
    """
    st = normalize_engine_status(status)
    if st not in ENGINE_TERMINAL_STATUSES:
        raise ValueError(
            f"apply_engine_exit only accepts terminal status, got: {status!r}")

    out = _as_record(record)
    out[FIELD_ENGINE_STATUS] = st
    if engine_task_id is not None:
        out[FIELD_ENGINE_TASK_ID] = str(engine_task_id)
    pid = _coerce_pid(engine_pid)
    if pid is not None:
        out[FIELD_ENGINE_PID] = pid
    if exit_at is not None:
        out[FIELD_EXIT_AT] = str(exit_at)
    else:
        out[FIELD_EXIT_AT] = str(out.get(FIELD_EXIT_AT) or "")
    out[FIELD_EXIT_CODE] = _coerce_exit_code(exit_code)
    if artifacts_landed is None:
        out[FIELD_ARTIFACTS_LANDED] = _coerce_optional_bool(
            out.get(FIELD_ARTIFACTS_LANDED))
    else:
        out[FIELD_ARTIFACTS_LANDED] = _coerce_optional_bool(artifacts_landed)
    return out


def _is_tracked_running(record, fields) -> bool:
    """Whether the record is still engine-live and needs liveness judgement.

    ``engine_status=running`` is the explicit case. A legacy record that only
    has ``run.status=running`` (written before the engine fields existed) is
    also tracked — its engine may be long gone — so a sweep backfills it
    instead of leaving it stuck on a field that never existed.
    """
    status = fields[FIELD_ENGINE_STATUS]
    if status == ENGINE_RUNNING:
        return True
    if status == ENGINE_UNKNOWN:
        return str(_as_record(record).get("status") or "").strip().lower() \
            == ENGINE_RUNNING
    return False


def _liveness(record, fields, alive_check):
    if alive_check is not None:
        return alive_check(_as_record(record))
    pid = fields[FIELD_ENGINE_PID]
    if pid is None:
        return None
    return pid_alive(pid, started_at=fields[FIELD_ENGINE_STARTED_AT])


def mark_engine_lost(record, *, artifacts_landed=None) -> dict:
    """Idempotently turn a dead-but-``running`` record into ``engine_status=failed``.

    A record that already reached a terminal engine status is returned
    unchanged, so repeated sweeps do not clobber an observed exit code/time.
    The lost record carries no ``exit_at``: no observable exit happened, and a
    scan's own clock is not the engine's exit time.
    """
    fields = build_engine_fields(record)
    if not _is_tracked_running(record, fields):
        return _as_record(record)
    return apply_engine_exit(
        record, status=ENGINE_FAILED, exit_at="",
        artifacts_landed=artifacts_landed)


def reconcile_record(record, *, alive_check=None, run_dir=None, stage=None,
                     stages=None) -> tuple[dict, bool]:
    """Return ``(record, changed)``; mark a running record lost when its engine died.

    ``alive_check(record)`` may return ``True`` (alive), ``False`` (dead) or
    ``None`` (cannot decide). ``None`` leaves the record untouched so a runtime
    without liveness data never marks a live run as lost.
    """
    fields = build_engine_fields(record)
    if not _is_tracked_running(record, fields):
        return _as_record(record), False

    alive = _liveness(record, fields, alive_check)
    if alive is not False:
        return _as_record(record), False
    artifacts = resolve_artifacts_landed(
        record, run_dir=run_dir, stage=stage, stages=stages)
    return mark_engine_lost(record, artifacts_landed=artifacts), True


def _record_stage(record) -> str:
    rec = _as_record(record)
    return str(rec.get("stage") or rec.get("current_stage") or "").strip()


class RunEngineRecordFile:

    def __init__(self, path: str):
        p = str(path or "").strip()
        if not p:
            raise ValueError("RunEngineRecordFile requires a non-empty path")
        self.path = p

    def read(self) -> dict:
        return read_json(self.path)

    def mark_started(self, *, engine_task_id=None, engine_pid=None, now=None) -> dict:
        with file_lock(self.path):
            rec = apply_engine_started(
                self.read(), engine_task_id=engine_task_id,
                engine_pid=engine_pid, now=now)
            atomic_write_json(self.path, rec)
            return rec

    def mark_exit(self, *, status, exit_code=None, exit_at=None,
                  engine_pid=None, engine_task_id=None,
                  artifacts_landed=None) -> dict:
        with file_lock(self.path):
            rec = apply_engine_exit(
                self.read(), status=status, exit_code=exit_code,
                exit_at=exit_at, engine_pid=engine_pid,
                engine_task_id=engine_task_id,
                artifacts_landed=artifacts_landed)
            atomic_write_json(self.path, rec)
            return rec

    def mark_lost(self, *, artifacts_landed=None) -> dict:
        with file_lock(self.path):
            rec = mark_engine_lost(
                self.read(), artifacts_landed=artifacts_landed)
            atomic_write_json(self.path, rec)
            return rec

    def view(self, *, process_alive=None, run_dir=None, stage=None,
             stages=None) -> dict:
        return expose_engine_state(
            self.read(), process_alive=process_alive,
            run_dir=run_dir, stage=stage, stages=stages)


def sweep_lost_runs(runs_root, *, alive_check=None, stages=None,
                    stage_of=None) -> dict:
    """Sweep ``runs/<id>/run.json`` marking dead running engines, idempotently.

    Only records that are engine-runnable (``engine_status=running``, or a
    legacy ``run.status=running`` without engine fields) and have a positive
    death verdict are rewritten; alive, terminal, or unknown-liveness records
    are left untouched. Read, judge and write happen under one file lock, so a
    concurrent start/exit is never overwritten by a stale snapshot. When
    ``stages`` (or a per-record ``stage``) is available, the landed-artifact
    flag is derived before the lost mark is written.
    """
    counts = {"scanned_ok": True, "scanned": 0, "marked_lost": 0,
              "alive": 0, "skipped": 0, "failed": 0, "run_ids": []}
    root = str(runs_root or "").strip()
    if not root or not os.path.isdir(root):
        counts["scanned_ok"] = False
        return counts

    try:
        names = sorted(os.listdir(root))
    except OSError as exc:
        log.warning("run_engine_status: list runs_root failed %s: %s", root, exc)
        counts["scanned_ok"] = False
        return counts

    stage_getter = stage_of if callable(stage_of) else _record_stage
    for name in names:
        if not is_safe_run_id(name):
            continue
        run_dir = os.path.join(root, name)
        if not os.path.isdir(run_dir):
            continue
        path = os.path.join(run_dir, RUN_RECORD_FILE)
        if not os.path.exists(path):
            continue
        counts["scanned"] += 1
        try:
            with file_lock(path):
                rec = read_json(path)
                fields = build_engine_fields(rec)
                if not _is_tracked_running(rec, fields):
                    counts["skipped"] += 1
                    continue
                alive = _liveness(rec, fields, alive_check)
                if alive is None:
                    counts["skipped"] += 1
                    continue
                if alive:
                    counts["alive"] += 1
                    continue
                artifacts = resolve_artifacts_landed(
                    rec, run_dir=run_dir, stage=stage_getter(rec),
                    stages=stages)
                atomic_write_json(
                    path, mark_engine_lost(rec, artifacts_landed=artifacts))
            counts["marked_lost"] += 1
            counts["run_ids"].append(name)
        except Exception as exc:  # noqa: BLE001 - one bad run must not stop the sweep
            log.warning("run_engine_status: sweep failed run=%s: %s", name, exc)
            counts["failed"] += 1
    return counts