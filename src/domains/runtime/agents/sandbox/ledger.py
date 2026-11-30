"""云沙箱盘上账本（JSONL）——Issue #4453 W1。

零依赖：**纯标准库**，不 import cubesandbox / executor / cloud_worker（红线 X3：
账本是被 executor/worker 共同引用的底层设施，反向 import 会造出模块级 import 环
（``scripts/check-arch.py`` R5 会直接报错），也让账本无法在无平台 SDK 的进程里复用）。

为什么需要它
============
近期观测窗口内平台数日建两千余箱（日均数百至上千量级，主体是探测批），grape 账上零
记录——worker 一挂就无对账依据，残留每箱烧 2C2G 配额，累积即
``CubeMaster 130597 no more resource``。台账（``grape_t_cloud_sandboxes``）在服务端、
且只在「上报过状态」时才有行；本账本是 **worker 侧的兜底事实源**：建箱前落
``creating``、拿到 id 回填、续租、kill 结果全落盘，进程重启/被杀后仍能据此收割。

存储形态（D1 裁定 = JSONL）
==========================
每行一个 JSON 状态快照，**append-only**；同 ``row`` 取最后一行（last-write-wins），
所以「更新」= 追加一行，不原地改文件。行数超 ``MAX_ROWS`` 时压缩为快照
（每行只保留最新状态），写同目录 ``.tmp`` 后 ``os.replace`` **原子替换**——中途崩溃
只会留下旧文件或新文件，不会半截。坏行逐行 try-parse 跳过并留痕（不因一行脏数据
丢掉整个账本）。

并发
====
同一进程内多线程（executor 续租线程 / 收割线程 / 建箱线程）都会写：进程内
``threading.RLock`` 保护文件级读改写，``sandbox_id`` 级锁保护同一箱的状态推进
（避免续租与 kill 交错产生「killed 后又 running」）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid

log = logging.getLogger("devops-bot")

# 账本文件名
LEDGER_FILENAME = "sandboxes.jsonl"

# 压缩阈值：行数超过它就把「每行最新状态」写成快照。
# 依据（issue-4453 spec §5 关键设计值表）：账本 JSONL >1000 行压缩为快照——单 worker 并发
# 账本压缩阈值（临时默认，env 可覆盖，登记于 issue-4453 spec §5）：
# 箱数受平台 quota 与单凭据 active 上限约束，稳态远小于 1000；该值只是「远大于稳态」的
# 安全压缩点，避免 JSONL 无限 append。
# <undecided: 需单凭据稳态箱数分布测量定压缩点>
def _env_int(name: str, default: int, lo: int = 1) -> int:
    """env 整数解析：缺失/脏值回落 default（worker 进程不因 env 拼写错误崩溃）。"""
    try:
        return max(lo, int(os.environ.get(name, str(default))))
    except Exception:  # noqa: BLE001
        return default


MAX_ROWS = _env_int("CLOUD_WORKER_LEDGER_MAX_ROWS", 1000, lo=10)

# 终态：不再是收割候选
TERMINAL_STATES = ("killed", "lost")

# 未终结（收割候选）：creating 无 id 超时、running 租约过期、kill_failed 待重试
OPEN_STATES = ("creating", "running", "kill_failed")

# 时间窗常量（依据 issue-4453 spec §5 关键设计值表逐项登记；无来源的标 <undecided>）
TASK_TTL = 900            # 任务箱租约 TTL（spec：续租 refresh(duration=900)、TTL 900s）
PROBE_TTL = 300           # 探针箱 TTL（spec：探针箱 300s，即建即杀留 300s 兜底）
LEASE_GRACE = 120         # 租约过期宽限（spec：宽限 120s；时序兼容 900+120 < 服务端窗口 1800）
TASK_HARD_DEADLINE = 14400   # 4h 硬上限（spec：CLOUD_WORKER_SANDBOX_MAX_LIFETIME 默认 14400s）
PROBE_HARD_DEADLINE = 900    # 探针箱 hard_deadline（spec：created+900s）
# 临时默认（env 可覆盖）：测量完成前以默认 120s 生效，登记于 docs/issue-4453/spec.md §5
# <undecided: 需建箱耗时测量>
CREATING_TIMEOUT = _env_int("CLOUD_WORKER_CREATING_TIMEOUT_S", 120)


def worker_instance_key() -> str:
    """本实例标识——``CLOUD_WORKER_CREDENTIAL_UID`` 前 8 位（install-worker.sh 写入）。

    与 ``cloud_worker._cred_state_dir()`` 同一取值口径（**不 import** 它，红线 X3），
    这样账本目录与 whoami.json / probe-state.json 同目录，实例级隔离。
    """
    key = os.environ.get("CLOUD_WORKER_CREDENTIAL_UID", "").strip()
    return key[:8] if key else ""


def state_dir() -> str:
    """实例状态目录（与 ``cloud_worker._cred_state_dir()`` 同口径，实例级隔离）。

    红线 X4「无锚不落盘」：没有 ``CLOUD_WORKER_CREDENTIAL_UID`` 锚的进程（服务端 A 机器
    建箱 / 本地调试 / 裸跑）**不写账本**——``get_ledger()`` 在这种情况下直接返回
    ``None``。本函数返回的全局路径只是 ``ledger_path()`` 的防御性默认值，**不是**
    「无锚回落全局账本、与 worker 共用路径」的口径。
    """
    key = worker_instance_key()
    if not key:
        return "/var/lib/grape/cloud-worker"
    return f"/var/lib/grape/cloud-worker/workers/{key}"


def owner_tag() -> str:
    """建箱归属标签值（写进平台 ``metadata.grape_owner``，也是防误杀判据之一）。

    无实例锚（服务端/A 机器建箱）→ 显式 ``server``（红线 X4：不抛错、不空键）。
    """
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
    """盘上 JSONL 账本实例。路径注入（测试用 tmp 路径），默认实例见 ``get_ledger()``。"""

    def __init__(self, path: str | None = None):
        self.path = path or ledger_path()
        self._lock = threading.RLock()
        self._id_locks: dict[str, threading.RLock] = {}
        self._last: dict[str, dict] = {}
        self._loaded = False
        self._bad_lines = 0

    # ---- 进程内锁 ----

    def _id_lock(self, sandbox_id: str) -> threading.RLock:
        with self._lock:
            lk = self._id_locks.get(sandbox_id)
            if lk is None:
                lk = self._id_locks[sandbox_id] = threading.RLock()
            return lk

    # ---- 读 ----

    def _load(self) -> dict[str, dict]:
        """读全文并按 row 折叠成「最新状态」（last-write-wins）。"""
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
        """全部已知行（每个 row 一条最新状态）。"""
        with self._lock:
            return list(self._load().values())

    def by_sandbox_id(self) -> dict[str, dict]:
        """sandbox_id → 行（同一 sandbox_id 多行时取最新 created_at）。"""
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
        """收割候选：state ∈ OPEN_STATES，可选按 owner 过滤。"""
        out = []
        for rec in self.rows():
            if (rec.get("state") or "") not in OPEN_STATES:
                continue
            if owner is not None and (rec.get("owner") or "") != owner:
                continue
            out.append(rec)
        return out

    # ---- 写 ----

    def _append_locked(self, rec: dict) -> None:
        """追加一行（调用方已持锁）。目录不存在时创建（实例目录可能首建）。"""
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
        merged.update({k: v for k, v in fields.items() if v is not None})
        merged["updated_at"] = _now()
        return self._write_locked(merged)

    def create(self, *, purpose: str = "task", task_id: str = "", issue_id: str = "",
               repo_key: str = "", request_id: str = "", owner: str | None = None,
               ttl: int | None = None, hard_deadline: int | None = None,
               provider_id: "int | str" = "", platform: str = "") -> dict:
        """落一条 ``creating`` 行；返回行记录（``row`` 用来回填 sandbox_id）。"""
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
        """拿回 sandbox_id 回填：creating → running，租约从此刻起算。"""
        with self._id_lock(sandbox_id):
            rec = self.get(row=row)
            if rec is None:
                return None
            _ttl = int(rec.get("lease_ttl") or TASK_TTL)
            return self._update(rec, sandbox_id=sandbox_id, state="running",
                                lease_expires_at=_now() + _ttl)

    def renew(self, sandbox_id: str, ttl: int | None = None) -> dict | None:
        """续租：把 ``lease_expires_at`` 推到 now+ttl（executor 每 180s 调一次）。"""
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
        """按 row 结案（建箱失败等「尚无 sandbox_id」场景无法按 id 定位）。"""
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
        """行数 > MAX_ROWS 时压缩为快照（每行最新状态），原子替换。"""
        with self._lock:
            if not force and self._line_count() <= MAX_ROWS:
                return False
            return self.compact()

    def compact(self) -> bool:
        """把「每行最新状态」写成快照并原子替换。返回是否执行了替换。"""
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
                os.replace(tmp, self.path)   # 原子替换：崩溃只会留旧文件或新文件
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


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except Exception:  # noqa: BLE001 - 脏值按默认
        return default


# ---- 进程级单例 ----

_LEDGER: SandboxLedger | None = None
_LEDGER_LOCK = threading.Lock()


def get_ledger() -> SandboxLedger | None:
    """本进程账本单例；**无实例锚（``CLOUD_WORKER_CREDENTIAL_UID`` 缺失）时返回 None**。

    为什么 None 而不是回落全局路径：无锚的进程（服务端 A 机器建箱、本地调试、
    裸跑）与云 worker 共用 ``/var/lib/grape/cloud-worker`` 会互相污染账本；
    且那些箱本来就 owner=server、不归任何 worker 收割（红线 X4 / N2）。
    调用方必须容忍 None——「账本不存在则跳过记账，不报错」（W3）。
    """
    global _LEDGER
    if not worker_instance_key():
        return None
    with _LEDGER_LOCK:
        if _LEDGER is None:
            _LEDGER = SandboxLedger()
        return _LEDGER


def reset_ledger_singleton() -> None:
    """测试/重装用：清空单例（不删盘上文件）。"""
    global _LEDGER
    with _LEDGER_LOCK:
        _LEDGER = None