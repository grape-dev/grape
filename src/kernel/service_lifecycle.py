"""进程退出归因埋点（Issue #4458 A 组，kernel 级、可被 mgmt/worker 复用）。

背景（2026-11-26 现网事件）：event 进程在 ``bg:asyncio_9`` 持锁 102.83s 后重启，
日志里没有 SIGTERM / ``Shutting down`` / 异常栈 / OOM 记录，运维无法区分崩溃、被
杀还是人工重启；启动序列（``kernel ports bound``）也无法与上一轮退出配对。

本模块提供统一的三路退出登记：

- 信号：``SIGTERM`` / ``SIGINT``（链式调用前一个 handler，不接管进程退出）；
- ``atexit``：正常解释器退出兜底；
- ASGI lifespan shutdown：uvicorn 优雅退出最可靠的路径；
- 未捕获异常：``sys.excepthook``。

所有路径经 ``emit_exit(reason)`` 汇聚：同一 ``boot_id`` 只落一条结构化
``service_exit``，reason 按 信号 > 未捕获异常 > lifespan > atexit 优先级，
更高优先级可在低优先级之后替换记录（``service_exit_update``）。记录含：

``boot_id / pid / exit_reason / last_request / last_lock(owner,held_s) / inflight``

启动序列行追加同一 ``boot_id``（见 ``contracts_wiring.bind_all``），运维可用一条
查询把「启动 ↔ 退出」配对。**不接管退出**：信号 handler 只记录并转交前一个
handler（通常是 uvicorn 的 should_exit），不主动 ``sys.exit``。

Issue #4458 复审（Required-1/2）两处口径修正：

- **计数去重**：``install_metrics`` 注册、``mark_service``（lifespan）、
  ``install_lifecycle``（入口）三处都可能触达启动记录，此前每 boot 至少
  记 2~3 条 ``start`` 而 ``exit`` 只有 1 条。现在 ``record_start`` / ``emit_exit``
  按 ``boot_id`` 各只计一次（同一 boot 重复调用不再写日志、不再自增）。
- **配对判定改 boot 维度**：``increase(start[1h]) > increase(exit[1h])`` 对「仍在
  运行、尚未退出」的进程天然成立，会长期误报。改为**启动时判定上一个 boot**：
  上一个 boot 登记过 start 却没有配对 exit（进程已死/不可达），才计一次
  ``grape_service_lifecycle_unpaired_boots_total{service}`` 并落一条
  ``service_lifecycle: unpaired_previous_boot`` 日志。运行中的进程不参与比较，
  因此不再有「正常运行也告警」的误报；判定依据是跨 boot 的状态标记
  （``GRAPE_LIFECYCLE_STATE_DIR``，默认 ``data/.lifecycle``，写失败静默降级）。

Issue #4458 第三轮复审（Required：容器 PID 1 下配对告警失效）口径修正：

- **容器内应用即 PID 1**：docker-compose / hosted entrypoint 直接 ``exec`` 起
  uvicorn，重启后 pid 仍是 1。此前 key=``service@pid``、``_pid_alive(pid==
  os.getpid())`` 直返存活 → 上一 boot 的标记总被判「自己仍在跑」，既不计数又
  被新条目覆盖，``GrapeServiceExitPairingMissing`` 在 SIGKILL/OOM/容器重建下
  永不触发。现在 **同 key 但 ``boot_id`` 不同即视为上一 boot 已结束**
  （``boot_id`` 本就每进程唯一），不再依赖 ``os.kill`` 判自己。
- **key 纳入实例身份**（``GRAPE_INSTANCE_ID`` > ``HOSTNAME``/``gethostname``）：
  多副本容器各自 PID 1 时 key 仍唯一，不会互判为孤儿。
- **跨 pid 命名空间不用 ``os.kill``**：仅同一实例（同 hostname/同命名空间）
  才用 ``os.kill`` 判活；不同实例只看标记 staleness 有界回收，不越权判定。
- **标记 read-modify-write 跨进程加锁**（``fcntl.flock``），写失败首条提
  warning（后续 debug），避免四容器并发启动互相覆盖或只读挂载下静默失效。
- **长跑进程不按 7 天淘汰**：仍存活的条目保留（不再 aging 掉标记）。
"""
from __future__ import annotations

import atexit
import contextlib
import json
import os
import signal
import sys
import threading
import time
import traceback
import uuid
from typing import Any

_BOOT_ID = uuid.uuid4().hex[:12]
_LOCK = threading.Lock()
_SERVICE = "grape"
_STARTED_AT = time.time()
_LAST_REQUEST: dict | None = None

# reason -> 优先级（高者可替换低者）
_REASON_PRIORITY = {
    "signal:sigterm": 40,
    "signal:sigint": 41,
    "uncaught_exception": 30,
    "lifespan_shutdown": 20,
    "atexit": 10,
}
# 同一 reason 只发一次；更高优先级可替换当前记录
_EMITTED_REASONS: set[str] = set()
_CURRENT_EXIT: dict | None = None
_HOOKS_INSTALLED = False
_PREV_HANDLERS: dict[int, Any] = {}
_PREV_EXCEPTHOOK: Any = None

_RECORD_MAX = 400
_STACK_FRAMES = 20
_STACK_LINE_MAX = 240
_STATE_FILENAME = "service_lifecycle_state.json"
_STATE_DIR_ENV = "GRAPE_LIFECYCLE_STATE_DIR"
_INSTANCE_ENV = "GRAPE_INSTANCE_ID"
_STATE_ENTRY_MAX_AGE_S = 7 * 24 * 3600
_STATE_WRITE_WARNED = False

_METRIC = None  # 可选 prometheus Counter（install_metrics 注入）
_METRIC_REGISTRY = None
_UNPAIRED_METRIC = None

# Issue #4458 复审（Required-1）：每 boot 只计一次的守卫 + 重放累计值。
# install_metrics 常晚于首次 record_start（入口先 install_lifecycle 再 import app），
# 因此 Counter 新建时用累计值补齐，避免「注册前的那次记录丢失」或「重复补计」。
_START_BOOT = ""
_EXIT_BOOT = ""
_TOTALS = {"start": 0, "exit": 0}
_UNPAIRED_TOTALS: dict[str, int] = {}


def boot_id() -> str:
    """本进程的启动标识（进程生命周期内恒定）。"""
    return _BOOT_ID


def new_boot_id() -> str:
    """供重启/测试显式换一个 boot_id（不改变已发出的启动行语义）。"""
    global _BOOT_ID
    _BOOT_ID = uuid.uuid4().hex[:12]
    return _BOOT_ID


def startup_attrs() -> dict:
    """启动日志追加字段（``kernel ports bound`` 等启动序列行使用）。"""
    return {"boot_id": _BOOT_ID, "pid": os.getpid()}


def mark_service(service: str) -> None:
    """声明当前进程角色并记录启动（不注册信号钩子，lifespan 入口使用）。"""
    global _SERVICE
    _SERVICE = str(service or "grape")
    record_start("start")


def _state_dir() -> str:
    """跨 boot 标记目录（``GRAPE_LIFECYCLE_STATE_DIR`` > ``<data>/.lifecycle``）。"""
    explicit = os.environ.get(_STATE_DIR_ENV, "").strip()
    if explicit:
        return explicit
    try:
        from src.kernel.config import LOG_DIR as _log_dir
        return os.path.join(os.path.dirname(_log_dir), ".lifecycle")
    except Exception:  # pragma: no cover - config 不可用时关闭标记
        return ""


def _state_path() -> str:
    base = _state_dir()
    return os.path.join(base, _STATE_FILENAME) if base else ""


def _read_state() -> dict:
    """读跨 boot 标记（损坏/不存在都当空，绝不阻断启动）。"""
    path = _state_path()
    if not path:
        return {}
    try:
        from src.kernel.localfs import read_text
        raw = read_text(path)
        if not raw:
            return {}
        data = json.loads(raw)
    except Exception:  # pragma: no cover - 标记文件损坏按无标记处理
        return {}
    boots = data.get("boots") if isinstance(data, dict) else None
    return boots if isinstance(boots, dict) else {}


def _write_state(boots: dict) -> None:
    global _STATE_WRITE_WARNED
    path = _state_path()
    if not path:
        return
    try:
        from src.kernel.localfs import write_text
        write_text(path, json.dumps({"boots": boots}, ensure_ascii=False, sort_keys=True))
    except Exception as e:  # noqa: BLE001 - 只读挂载/无写权限时降级，不影响启动与退出
        try:
            from src.kernel.config import log
            if not _STATE_WRITE_WARNED:
                # Issue #4458 复审：整条能力失效（只读挂载/权限缺失）必须可见一次，
                # 否则「配对告警已停用」只能靠猜测。只提一次，避免刷屏。
                _STATE_WRITE_WARNED = True
                log.warning(
                    f"service_lifecycle state write disabled ({path}): {e} "
                    "— boot pairing alerts will stop working until writable")
            else:
                log.debug(f"service_lifecycle state write skipped ({path}): {e}")
        except Exception:  # pragma: no cover
            pass


@contextlib.contextmanager
def _state_lock():
    """跨进程串行化标记文件的 read-modify-write（多容器共享同一卷并发启动）。

    用同目录 ``<state>.lock`` 上的 ``fcntl.flock``；Windows / 无 fcntl 环境退化为
    进程内直通（写入仍是 localfs 原子替换，不会半写，只是不串行化）。
    """
    path = _state_path()
    if not path:
        yield
        return
    lock_path = path + ".lock"
    handle = None
    try:
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)) or ".", exist_ok=True)
        handle = open(lock_path, "a+")
    except Exception:  # pragma: no cover - 目录不可写时直通
        handle = None
    if handle is None:
        yield
        return
    fcntl = None
    try:
        import fcntl as _fcntl
        fcntl = _fcntl
    except Exception:  # pragma: no cover - 非 POSIX
        fcntl = None
    try:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except Exception:  # pragma: no cover - 锁失败退化为直通
                pass
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except Exception:  # pragma: no cover
                pass
        try:
            handle.close()
        except Exception:  # pragma: no cover
            pass


def _instance_id() -> str:
    """当前实例身份（容器 id / hostname），用于把状态 key 限定在自身 pid 命名空间。

    docker 默认把容器短 id 设为 hostname，故多副本各 PID 1 时 key 仍唯一；
    显式部署可用 ``GRAPE_INSTANCE_ID`` 覆盖。缺失时退化为 ``unknown``。
    """
    explicit = os.environ.get(_INSTANCE_ENV, "").strip()
    if explicit:
        return explicit[:128]
    host = os.environ.get("HOSTNAME", "").strip()
    if not host:
        try:
            import socket
            host = socket.gethostname()
        except Exception:  # pragma: no cover
            host = ""
    return (host or "unknown")[:128]


def _pid_alive(pid) -> bool:
    """进程是否仍存活（判不了按存活处理：宁可漏报，不制造误报）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # pragma: no cover - 无 /proc 或信号不可用时保守判存活
        return True
    return True


def _boot_key() -> str:
    """状态标记 key：``service@instance@pid``。

    纳入实例身份（hostname/容器 id）后，多副本容器各 PID 1 时 key 仍唯一，
    不会互判为孤儿（Issue #4458 第三轮复审 Required）。
    """
    return f"{_SERVICE}@{_instance_id()}@{os.getpid()}"


def _begin_boot_marker() -> list[dict]:
    """登记本次 boot，并返回「上一批已被判定无配对退出」的 boot 记录（Issue #4458）。

    判定口径（第三轮复审 Required）：容器内应用即 PID 1，重启后 ``os.getpid()``
    仍是同一个 1，因此**同 key 但 ``boot_id`` 不同**必须视为「上一 boot 已结束」，
    改由 boot_id 唯一性判定，不再用 ``os.kill`` 判「自己还活着」。

    - 同实例（同 pid 命名空间）不同 pid 的已死条目 → 用 ``os.kill`` 判活；
    - 不同实例（跨 pid 命名空间）不用 ``os.kill``，只按 staleness 有界回收，
      且不越权计数（各实例只判自己上一 boot）；
    - 仍存活的条目保留（长跑进程不按 7 天淘汰）；干净退出与已判定条目不重复计数。
    """
    current_key = _boot_key()
    instance = _instance_id()
    with _state_lock():
        boots = _read_state()
        now = time.time()
        unpaired: list[dict] = []
        keep: dict[str, dict] = {}
        for key, entry in list(boots.items()):
            if not isinstance(entry, dict):
                continue
            if key == current_key:
                # 同实例键：要么是本次 boot 的幂等重入，要么是同实例上一 boot
                # （容器 PID 1 重启 / 同主机 pid 复用）。boot_id 每进程唯一，
                # 不同 boot_id 即上一 boot 已结束——绝不因 pid==自己而判存活。
                if str(entry.get("boot_id") or "") == _BOOT_ID:
                    keep[key] = entry
                    continue
                if (str(entry.get("service") or "") == _SERVICE
                        and not bool(entry.get("clean_exit"))):
                    unpaired.append(entry)  # 已判定 → 移除以避免重复计数
                continue  # 干净退出 / 已判定：回收
            same_service = str(entry.get("service") or "") == _SERVICE
            # 旧格式条目无 instance 字段：保守视为本实例（同命名空间）
            same_instance = str(entry.get("instance") or instance) == instance
            age = now - float(entry.get("updated_at") or entry.get("started_at") or 0)
            if same_instance:
                alive = _pid_alive(entry.get("pid"))
                stale = False
            else:
                # 跨 pid 命名空间 os.kill 无意义：仅用 staleness 有界回收
                alive = False
                stale = age >= _STATE_ENTRY_MAX_AGE_S
            if alive:
                # 仍在跑（含并发同类实例）：保留，且不因超龄淘汰（长跑进程不丢标记）
                keep[key] = entry
                continue
            if same_service and same_instance and not stale:
                # 同实例、同命名空间的已死上一 boot → 缺 exit 计一次
                if not bool(entry.get("clean_exit")):
                    unpaired.append(entry)
                continue  # 回收（重启多次只计一次）
            if stale:
                continue  # 跨实例/跨 service 的超期条目：有界回收，不越权判定
            # 未超期：留给其自身（或其它 service）的下一次启动判定，不能在此删
            keep[key] = entry
        keep[current_key] = {
            "boot_id": _BOOT_ID, "service": _SERVICE, "instance": instance,
            "pid": os.getpid(), "started_at": now, "updated_at": now,
            "clean_exit": False,
        }
        _write_state(keep)
    return unpaired


def _mark_clean_exit() -> None:
    """在跨 boot 标记里把本 boot 标成「已记录退出」（下一 boot 不再判它缺失）。"""
    key = _boot_key()
    with _state_lock():
        boots = _read_state()
        entry = boots.get(key) if isinstance(boots, dict) else None
        if not isinstance(entry, dict):
            entry = {"boot_id": _BOOT_ID, "service": _SERVICE, "pid": os.getpid(),
                     "instance": _instance_id(), "started_at": _STARTED_AT}
        entry["clean_exit"] = True
        entry["updated_at"] = time.time()
        entry["boot_id"] = _BOOT_ID
        if isinstance(boots, dict):
            boots[key] = entry
            _write_state(boots)


def _note_unpaired(prev: dict) -> None:
    """登记一次「上一个 boot 无配对退出」：计数 + 带两个 boot_id 的告警日志。"""
    service = str(prev.get("service") or _SERVICE)
    with _LOCK:
        _UNPAIRED_TOTALS[service] = int(_UNPAIRED_TOTALS.get(service, 0)) + 1
    try:
        from src.kernel.config import log
        log.warning(
            "service_lifecycle: unpaired_previous_boot previous_boot_id=%s boot_id=%s "
            "previous_pid=%s service=%s previous_started_at=%s exit_record=missing",
            prev.get("boot_id", "-"), _BOOT_ID, prev.get("pid", "-"), service,
            prev.get("started_at", "-"))
    except Exception:  # pragma: no cover - 告警日志失败不得阻断启动
        pass
    _inc_unpaired(service)


def unpaired_boot_count(service: str | None = None) -> int:
    """已判定「上一个 boot 缺 exit」的次数（service 为空时合计；测试/面板用）。"""
    with _LOCK:
        if service is None:
            return sum(int(v) for v in _UNPAIRED_TOTALS.values())
        return int(_UNPAIRED_TOTALS.get(str(service), 0))


def record_start(event: str = "start", extra: dict | None = None) -> dict:
    """记录一次进程启动（与退出记录共用 boot_id）。

    Issue #4458 复审（Required-1）：**同一 boot 只记一次**——重复调用（注册时、
    ``mark_service``、``install_lifecycle``）不再写第二条 start 行、不再自增计数，
    保证 start/exit 在同一个 boot 上 1:1。
    """
    global _START_BOOT
    rec = {"event": event, "boot_id": _BOOT_ID, "pid": os.getpid(),
           "service": _SERVICE, "started_at": _STARTED_AT}
    if extra:
        rec.update(extra)
    with _LOCK:
        first = _START_BOOT != _BOOT_ID
        if first:
            _START_BOOT = _BOOT_ID
            _TOTALS["start"] = int(_TOTALS.get("start", 0)) + 1
    if not first:
        return rec
    unpaired = _begin_boot_marker()
    try:
        from src.kernel.config import log
        log.info("service_lifecycle: event=%s boot_id=%s pid=%s service=%s",
                 event, _BOOT_ID, rec["pid"], _SERVICE,
                 extra={**rec, "service_event": event})
    except Exception:  # pragma: no cover - 启动日志失败不得阻断启动
        pass
    _inc_metric(event)
    for prev in unpaired:
        _note_unpaired(prev)
    return rec


def _inc_metric(event: str, amount: int = 1) -> None:
    if _METRIC is None or amount <= 0:
        return
    try:
        _METRIC.labels(event=event).inc(amount)
    except Exception:  # pragma: no cover - 指标绝不阻断主流程
        pass


def _inc_unpaired(service: str, amount: int = 1) -> None:
    if _UNPAIRED_METRIC is None or amount <= 0:
        return
    try:
        _UNPAIRED_METRIC.labels(service=str(service or _SERVICE)).inc(amount)
    except Exception:  # pragma: no cover - 指标绝不阻断主流程
        pass


def install_metrics(registry) -> None:
    """把生命周期指标注册到 registry（幂等，并按累计值重放一次）。

    ``grape_service_lifecycle_events_total{event}``：每 boot start/exit 各 1 次；
    ``grape_service_lifecycle_unpaired_boots_total{service}``：上一次 boot 缺 exit 的次数。
    新建 Counter 时用模块累计值补齐（入口 install_lifecycle 早于本函数的情况），
    补一次即止——重复补计会重新制造「start 计数偏多」的老问题。
    """
    global _METRIC, _METRIC_REGISTRY, _UNPAIRED_METRIC
    if registry is _METRIC_REGISTRY and _METRIC is not None:
        return
    try:
        from prometheus_client import Counter
        _METRIC = Counter(
            "grape_service_lifecycle_events_total",
            "Process lifecycle events (start/exit) for boot_id pairing (Issue #4458).",
            ["event"],
            registry=registry,
        )
        _UNPAIRED_METRIC = Counter(
            "grape_service_lifecycle_unpaired_boots_total",
            "Boots whose previous process stopped without a paired service_exit record "
            "(Issue #4458); running processes are never counted.",
            ["service"],
            registry=registry,
        )
        _METRIC_REGISTRY = registry
    except ValueError:  # pragma: no cover - 同一 registry 重复注册
        return
    except Exception:  # pragma: no cover
        return
    _inc_metric("start", int(_TOTALS.get("start", 0)))
    _inc_metric("exit", int(_TOTALS.get("exit", 0)))
    for svc, n in list(_UNPAIRED_TOTALS.items()):
        _inc_unpaired(svc, int(n))


def record_request(method: str, path: str, status: int) -> None:
    """中间件调用：记录最后处理过的请求（退出记录会带上）。"""
    global _LAST_REQUEST
    try:
        _LAST_REQUEST = {"method": str(method or ""), "path": str(path or "")[:200],
                         "status": int(status), "at": time.time()}
    except Exception:  # pragma: no cover
        pass


def last_request() -> dict | None:
    return dict(_LAST_REQUEST) if _LAST_REQUEST else None


def _truncate(value: Any, limit: int = _RECORD_MAX) -> str:
    text = "" if value is None else str(value)
    return text[:limit] + ("…" if len(text) > limit else "")


def _stack_summary(exc: BaseException | None = None) -> list[str]:
    try:
        if exc is not None:
            lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        else:
            lines = traceback.format_stack()
    except Exception:  # pragma: no cover
        return []
    out = []
    for line in lines[-_STACK_FRAMES:]:
        for sub in str(line).rstrip("\n").splitlines():
            out.append(sub[:_STACK_LINE_MAX] + ("…" if len(sub) > _STACK_LINE_MAX else ""))
    return out[-_STACK_FRAMES:]


def _last_lock() -> dict | None:
    try:
        from src.kernel.db_lock_metrics import last_hold_snapshot
        return last_hold_snapshot()
    except Exception:  # pragma: no cover
        return None


def _inflight() -> int:
    try:
        from src.kernel.db_lock_metrics import snapshot
        return len(snapshot())
    except Exception:  # pragma: no cover
        return 0


def _priority(reason: str) -> int:
    return _REASON_PRIORITY.get(str(reason or ""), 0)


def emit_exit(reason: str, exc: BaseException | None = None,
              *, extra: dict | None = None) -> dict | None:
    """登记一次进程退出（幂等 + reason 优先级）。

    返回本次落地的记录；重复 reason 或更低优先级返回 ``None``。
    """
    global _CURRENT_EXIT, _EXIT_BOOT
    reason = str(reason or "unknown")
    with _LOCK:
        prior = _CURRENT_EXIT
        if prior is not None and _priority(reason) <= _priority(prior.get("exit_reason", "")):
            return None
        if reason in _EMITTED_REASONS:
            return None
        _EMITTED_REASONS.add(reason)
        first_exit = _EXIT_BOOT != _BOOT_ID
        if first_exit:
            _EXIT_BOOT = _BOOT_ID
            _TOTALS["exit"] = int(_TOTALS.get("exit", 0)) + 1
        rec = {
            "service_exit": True,
            "service": _SERVICE,
            "boot_id": _BOOT_ID,
            "pid": os.getpid(),
            "exit_reason": reason,
            "uptime_s": round(time.time() - _STARTED_AT, 3),
            "last_request": last_request(),
            "last_lock": _last_lock(),
            "inflight_lock_holders": _inflight(),
        }
        if prior is not None:
            rec["previous_exit_reason"] = prior.get("exit_reason")
        if exc is not None:
            rec["exc_type"] = type(exc).__name__
            rec["exc_repr"] = _truncate(repr(exc))
            rec["exc_stack"] = _stack_summary(exc)
        if extra:
            rec.update(extra)
        _CURRENT_EXIT = rec
    _log_exit(rec, update=prior is not None)
    if first_exit:
        # Issue #4458 复审（Required-1）：同一 boot 的 exit 只计一次——后续
        # 更高优先级的 service_exit_update 只更新记录/日志，不再自增计数。
        _inc_metric("exit")
        _mark_clean_exit()
    return rec


def _log_exit(rec: dict, *, update: bool) -> None:
    from src.kernel.config import log

    label = "service_exit_update" if update else "service_exit"
    lr = rec.get("last_request") or {}
    ll = rec.get("last_lock") or {}
    msg = (
        f"{label}: boot_id={rec['boot_id']} pid={rec['pid']} "
        f"exit_reason={rec['exit_reason']} uptime={rec['uptime_s']}s "
        f"last_request={lr.get('method', '-')} {lr.get('path', '-')} "
        f"status={lr.get('status', '-')} "
        f"last_lock={ll.get('owner', '-')} held={ll.get('held_s', '-')}s "
        f"owner_kind={ll.get('owner_kind', '-')} inflight={rec['inflight_lock_holders']}"
    )
    if rec.get("exc_type"):
        msg += f" exc_type={rec['exc_type']} exc_repr={rec.get('exc_repr', '')}"
        stack = rec.get("exc_stack") or []
        if stack:
            msg += "\n" + "\n".join(stack)
    extra = {k: v for k, v in rec.items() if k != "service_exit"}
    try:
        if rec["exit_reason"] in ("uncaught_exception",) or _priority(rec["exit_reason"]) >= 30:
            log.error(msg, extra=extra)
        else:
            log.warning(msg, extra=extra)
    except Exception:  # pragma: no cover - 退出日志失败不得影响退出
        pass


def current_exit() -> dict | None:
    """最近一次落地的退出记录（测试/调试用）。"""
    return dict(_CURRENT_EXIT) if _CURRENT_EXIT else None


def _signal_handler(signum, frame):  # pragma: no cover - 真实信号路径
    name = "sigterm" if signum == getattr(signal, "SIGTERM", None) else (
        "sigint" if signum == getattr(signal, "SIGINT", None) else f"sig{signum}")
    emit_exit(f"signal:{name}")
    prev = _PREV_HANDLERS.get(signum)
    if callable(prev) and prev is not _signal_handler:
        try:
            prev(signum, frame)
        except Exception:
            pass


def _excepthook(exc_type, exc, tb):  # pragma: no cover - 真实未捕获异常
    try:
        emit_exit("uncaught_exception", exc)
    finally:
        prev = _PREV_EXCEPTHOOK
        if callable(prev):
            try:
                prev(exc_type, exc, tb)
            except Exception:
                pass
        else:
            sys.__excepthook__(exc_type, exc, tb)


def install_lifecycle(service: str = "grape") -> bool:
    """注册三路退出钩子（幂等；非主线程信号注册失败只降级，不抛）。

    返回是否首次安装。调用方应在进程启动早期调用一次。
    """
    global _SERVICE, _HOOKS_INSTALLED, _PREV_EXCEPTHOOK
    _SERVICE = str(service or "grape")
    with _LOCK:
        if _HOOKS_INSTALLED:
            return False
        _HOOKS_INSTALLED = True
    atexit.register(lambda: emit_exit("atexit"))
    _PREV_EXCEPTHOOK = sys.excepthook
    sys.excepthook = _excepthook
    try:
        for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
            if sig is None:
                continue
            try:
                _PREV_HANDLERS[sig] = signal.getsignal(sig)
                signal.signal(sig, _signal_handler)
            except (ValueError, OSError):
                # 非主线程 / 嵌入环境：signal 注册不可用，lifespan/atexit 仍兜底
                continue
    except Exception:  # pragma: no cover
        pass
    record_start("start")
    return True


def _reset_for_tests() -> None:  # pragma: no cover - 仅测试使用
    global _EMITTED_REASONS, _CURRENT_EXIT, _LAST_REQUEST, _HOOKS_INSTALLED, _PREV_EXCEPTHOOK
    global _START_BOOT, _EXIT_BOOT, _TOTALS, _UNPAIRED_TOTALS, _METRIC, _METRIC_REGISTRY
    global _UNPAIRED_METRIC, _STATE_WRITE_WARNED
    with _LOCK:
        _EMITTED_REASONS = set()
        _CURRENT_EXIT = None
        _LAST_REQUEST = None
        _HOOKS_INSTALLED = False
        _PREV_EXCEPTHOOK = None
        _START_BOOT = ""
        _EXIT_BOOT = ""
        _TOTALS = {"start": 0, "exit": 0}
        _UNPAIRED_TOTALS = {}
        _METRIC = None
        _METRIC_REGISTRY = None
        _UNPAIRED_METRIC = None
        _STATE_WRITE_WARNED = False