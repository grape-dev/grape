from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid

from src.kernel.sandbox_states import (
    ABNORMAL_TERMINAL_SANDBOX_STATES,
    RECLAIMABLE_SANDBOX_STATES,
)

log = logging.getLogger("devops-bot")

LEDGER_FILENAME = "sandboxes.jsonl"

# 压缩阈值：行数超过它就把「每行最新状态」写成快照。
# 依据（issue-4453 spec §5 关键设计值表）：账本 JSONL >1000 行压缩为快照——单 worker 并发
# 账本压缩阈值（临时默认，env 可覆盖，登记于 issue-4453 spec §5）：
# 箱数受平台 quota 与单凭据 active 上限约束，稳态远小于 1000；该值只是「远大于稳态」的
# 安全压缩点，避免 JSONL 无限 append。
# <undecided: 需单凭据稳态箱数分布测量定压缩点>
def _env_int(name: str, default: int, lo: int = 1) -> int:
    try:
        return max(lo, int(os.environ.get(name, str(default))))
    except Exception:  # noqa: BLE001
        return default


MAX_ROWS = _env_int("CLOUD_WORKER_LEDGER_MAX_ROWS", 1000, lo=10)

# 台账状态词表来自 kernel 单一来源（与主控对账 sweeper 共用，避免两侧分叉）：
# 终态 = 沙箱确定死亡，不再是收割候选；
# 未终结 = creating 无 id 超时、running 租约过期、kill_failed 待重试。
TERMINAL_STATES = tuple(sorted(ABNORMAL_TERMINAL_SANDBOX_STATES))

OPEN_STATES = tuple(sorted(RECLAIMABLE_SANDBOX_STATES))

# 时间窗常量（依据 issue-4453 spec §5 关键设计值表逐项登记；无来源的标 <undecided>）
# 临时默认（env 可覆盖）：测量完成前以默认 120s 生效，登记于 docs/issue-4453/spec.md §5
# <undecided: 需建箱耗时测量>
TASK_TTL = 900
PROBE_TTL = 300
LEASE_GRACE = 120
TASK_HARD_DEADLINE = 14400
PROBE_HARD_DEADLINE = 900
CREATING_TIMEOUT = _env_int("CLOUD_WORKER_CREATING_TIMEOUT_S", 120)


def worker_instance_key() -> str:
    key = os.environ.get("CLOUD_WORKER_CREDENTIAL_UID", "").strip()
    return key[:8] if key else ""


def state_dir() -> str:
    key = worker_instance_key()
    if not key:
        return "/var/lib/grape/cloud-worker"
    return f"/var/lib/grape/cloud-worker/workers/{key}"


def owner_tag() -> str:
    return worker_instance_key() or "server"


def ledger_path(base_dir: str | None = None) -> str:
    return os.path.join(base_dir or state_dir(), LEDGER_FILENAME)


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    import datetime as _dt

    return _dt.datetime.fromtimestamp(ts if ts is not None else _now(),
                                      _dt.timezone.utc).isoformat()


class SandboxLedger:

    def __init__(self, path: str | None = None):
        self.path = path or ledger_path()
        self._lock = threading.RLock()
        self._id_locks: dict[str, threading.RLock] = {}
        self._last: dict[str, dict] = {}
        self._loaded = False
        self._bad_lines = 0


    def _id_lock(self, sandbox_id: str) -> threading.RLock:
        with self._lock:
            lk = self._id_locks.get(sandbox_id)
            if lk is None:
                lk = self._id_locks[sandbox_id] = threading.RLock()
            return lk


    def _load(self) -> dict[str, dict]:
        with self._lock:
            return self._load_locked()

    def _load_locked(self) -> dict[str, dict]:
        if self._loaded:
            return self._last
        last: dict[str, dict] = {}
        bad = 0
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                for _ln, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001 - 坏行逐行跳过并留痕
                        bad += 1
                        log.warning(f"[ledger] skip malformed line {_ln} in {self.path}")
                        continue
                    if not isinstance(rec, dict) or not rec.get("row"):
                        bad += 1
                        log.warning(f"[ledger] skip record without row id at line {_ln}")
                        continue
                    last[str(rec["row"])] = rec
        except FileNotFoundError:
            last = {}
        except Exception as e:  # noqa: BLE001 - 文件不可读按空账本（下次建箱会重建）
            log.warning(f"[ledger] read failed ({self.path}): {e}")
            last = {}
        self._last = last
        self._bad_lines = bad
        self._loaded = True
        return last

    def rows(self) -> list[dict]:
        with self._lock:
            return list(self._load().values())

    def by_sandbox_id(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for rec in self.rows():
            sid = rec.get("sandbox_id") or ""
            if not sid:
                continue
            cur = out.get(sid)
            if cur is None or float(rec.get("created_at") or 0) >= float(cur.get("created_at") or 0):
                out[sid] = rec
        return out

    def get(self, sandbox_id: str = "", row: str = "") -> dict | None:
        with self._lock:
            if row:
                return self._load().get(row)
            if sandbox_id:
                return self.by_sandbox_id().get(sandbox_id)
            return None

    def open_rows(self, owner: str | None = None) -> list[dict]:
        out = []
        for rec in self.rows():
            if (rec.get("state") or "") not in OPEN_STATES:
                continue
            if owner is not None and (rec.get("owner") or "") != owner:
                continue
            out.append(rec)
        return out


    def _append_locked(self, rec: dict) -> None:
        d = os.path.dirname(self.path)
        if d:
            try:
                os.makedirs(d, exist_ok=True)
            except Exception as e:  # noqa: BLE001 - 目录不可建：记账失败但不阻断业务
                log.warning(f"[ledger] cannot create dir {d}: {e}")
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")

    def _write_locked(self, rec: dict) -> dict:
        with self._lock:
            self._load_locked()
            self._last[str(rec["row"])] = rec
            try:
                self._append_locked(rec)
            except Exception as e:  # noqa: BLE001 - 落盘失败不阻断业务（内存态仍在）
                log.warning(f"[ledger] append failed ({self.path}): {e}")
            return rec

    def _update(self, rec: dict, **fields) -> dict:
        merged = dict(rec)
        _old_state = str(rec.get("state") or "")
        _new_state = str(fields.get("state") or "")
        merged.update({k: v for k, v in fields.items() if v is not None})
        if _new_state and _new_state != _old_state and "generation" not in fields:
            merged["generation"] = int(rec.get("generation") or 0) + 1
        merged["updated_at"] = _now()
        return self._write_locked(merged)

    def create(self, *, purpose: str = "task", task_id: str = "", issue_id: str = "",
               repo_key: str = "", request_id: str = "", owner: str | None = None,
               ttl: int | None = None, hard_deadline: int | None = None,
               provider_id: "int | str" = "", platform: str = "") -> dict:
        _ttl = int(ttl if ttl is not None else (PROBE_TTL if purpose == "probe" else TASK_TTL))
        _hard = int(hard_deadline if hard_deadline is not None else
                    (PROBE_HARD_DEADLINE if purpose == "probe" else
                     _env_int("CLOUD_WORKER_SANDBOX_MAX_LIFETIME", TASK_HARD_DEADLINE)))
        now = _now()
        rec = {
            "row": uuid.uuid4().hex,
            "sandbox_id": "",
            "request_id": request_id or uuid.uuid4().hex,
            "task_id": task_id or "",
            "issue_id": issue_id or "",
            "repo_key": repo_key or "",
            "purpose": purpose or "task",
            "owner": owner if owner is not None else owner_tag(),
            # 收割/对账要按行定位平台与 provider 配置（否则 worker 重启后不知道把
            # 这行交给哪个平台 SDK 去 kill）
            "provider_id": str(provider_id or ""),
            "platform": platform or "",
            "state": "creating",
            "generation": 1,
            "created_at": now,
            "updated_at": now,
            "lease_expires_at": now + _ttl,
            "lease_ttl": _ttl,
            "hard_deadline": now + _hard,
            "kill_attempts": 0,
            "last_error": "",
        }
        with self._lock:
            self._write_locked(rec)
        self._maybe_compact()
        return rec

    def bind(self, row: str, sandbox_id: str) -> dict | None:
        with self._id_lock(sandbox_id):
            rec = self.get(row=row)
            if rec is None:
                return None
            _ttl = int(rec.get("lease_ttl") or TASK_TTL)
            return self._update(rec, sandbox_id=sandbox_id, state="running",
                                lease_expires_at=_now() + _ttl)

    def renew(self, sandbox_id: str, ttl: int | None = None) -> dict | None:
        with self._id_lock(sandbox_id):
            rec = self.get(sandbox_id=sandbox_id)
            if rec is None or (rec.get("state") or "") in TERMINAL_STATES:
                return None
            _ttl = int(ttl if ttl is not None else (rec.get("lease_ttl") or TASK_TTL))
            self._maybe_compact()
            return self._update(rec, lease_expires_at=_now() + _ttl, lease_ttl=_ttl,
                                last_seen_at=_now())

    def set_state(self, sandbox_id: str, state: str, last_error: str = "",
                  kill_attempts: int | None = None) -> dict | None:
        with self._id_lock(sandbox_id or "-"):
            rec = self.get(sandbox_id=sandbox_id)
            if rec is None:
                return None
            fields = {"state": state}
            if last_error:
                fields["last_error"] = str(last_error)[:200]
            if kill_attempts is not None:
                fields["kill_attempts"] = int(kill_attempts)
            if state in TERMINAL_STATES:
                fields["closed_at"] = _now()
            return self._update(rec, **fields)

    def drop_row(self, row: str, state: str = "lost", last_error: str = "") -> dict | None:
        with self._lock:
            rec = self.get(row=row)
            if rec is None:
                return None
            fields = {"state": state or "lost", "closed_at": _now()}
            if last_error:
                fields["last_error"] = str(last_error)[:200]
            return self._update(rec, **fields)

    def bump_kill_attempts(self, sandbox_id: str, last_error: str = "",
                           state: str = "kill_failed") -> dict | None:
        with self._id_lock(sandbox_id or "-"):
            rec = self.get(sandbox_id=sandbox_id)
            if rec is None:
                return None
            n = int(rec.get("kill_attempts") or 0) + 1
            fields = {"kill_attempts": n, "state": state}
            if last_error:
                fields["last_error"] = str(last_error)[:200]
            return self._update(rec, **fields)

    # ---- 压缩 ----

    def _line_count(self) -> int:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return sum(1 for _ in f)
        except Exception:  # noqa: BLE001
            return 0

    def _maybe_compact(self, force: bool = False) -> bool:
        with self._lock:
            if not force and self._line_count() <= MAX_ROWS:
                return False
            return self.compact()

    def compact(self) -> bool:
        with self._lock:
            last = self._load()
            tmp = f"{self.path}.tmp.{os.getpid()}.{threading.get_ident()}"
            d = os.path.dirname(self.path)
            try:
                if d:
                    os.makedirs(d, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    for rec in last.values():
                        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except Exception:  # noqa: BLE001 - 平台不支持 fsync 不致命
                        pass
                os.replace(tmp, self.path)
            except Exception as e:  # noqa: BLE001 - 压缩失败不阻断业务
                log.warning(f"[ledger] compact failed ({self.path}): {e}")
                try:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                except Exception:  # noqa: BLE001
                    pass
                return False
            log.info(f"[ledger] compacted {self.path}: {len(last)} open/closed rows")
            return True


# ---- 进程级单例 ----

_LEDGER: SandboxLedger | None = None
_LEDGER_LOCK = threading.Lock()


def get_ledger() -> SandboxLedger | None:
    global _LEDGER
    if not worker_instance_key():
        return None
    with _LEDGER_LOCK:
        if _LEDGER is None:
            _LEDGER = SandboxLedger()
        return _LEDGER


def reset_ledger_singleton() -> None:
    global _LEDGER
    with _LEDGER_LOCK:
        _LEDGER = None