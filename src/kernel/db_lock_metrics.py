"""db_lock 排障：可安装指标 + 持有者/等待者跟踪（kernel 层，零域依赖）。

背景（2026-11-23 现网卡顿排查）：mgmt 进程用一把进程级 ``threading.RLock``
（``src/kernel/session_manager.py: db_lock``）串起所有数据库访问。某条重查询在
``with db_lock:`` 里跑 100s 时，同进程其它请求全部排队，日志里只能看到「所有请求
同一秒结束」，看不出是谁拿住了锁——因为锁本身的等待/持有完全没埋点。

本模块提供：
1. ``TrackedRLock``：行为与 ``threading.RLock`` 一致（可重入、支持 with / acquire(timeout)），
   额外记录等待时长、持有时长、当前等待者数、当前持有者。
2. Prometheus 收集器（由 insight 域的 registry 调 ``install(registry)`` 注入，口径与
   ``src/kernel/gsb/metrics.py`` / ``src/kernel/org_metrics.py`` 一致）：
      grape_db_lock_wait_seconds{owner}   Histogram  等锁时长
      grape_db_lock_hold_seconds{owner}   Histogram  持锁时长
      grape_db_lock_waiters               Gauge      当前等锁线程数
      grape_db_lock_holder{owner}         Gauge      当前持锁者（1=持有中，0=已释放）
      grape_db_lock_holds_total{owner}    Counter    持锁次数
   ``owner`` = 请求路径归一化（数字/uuid 段 → {id}）或后台线程名，基数有界。
3. 慢等待 / 慢持有日志（默认阈值 2s，可用 DB_LOCK_SLOW_WAIT_S / DB_LOCK_SLOW_HOLD_S 调）：
   ``db_lock slow wait`` 由等待者打印，带 holder 的 owner/request_id；
   ``db_lock slow hold`` 由持有者在释放时打印。两条日志都进 Loki，可按
   ``db_lock``/``holder`` 直接检索到「谁把后续请求挡住了」。
4. **持有中看门狗**（Issue #4295）：后台守护线程按 1s 周期读 ``snapshot()``，
   某 owner 持有超过 ``DB_LOCK_WATCHDOG_HOLD_S``（默认 5s）时**当场**打 ERROR 并
   dump 持锁线程栈（同 owner 60s 内只打一次）。慢持有日志只在 release 后才出现，
   100s 级的持有过去只能事后回看；看门狗让最长持有者当场可定位。
   看门狗随 ``session_manager`` 导入就位，并通过 ``os.register_at_fork`` 在每个
   fork 子进程里复位状态并重启（gunicorn ``--preload`` 形态下 worker 也有看门狗）。
   另可在 ``DB_LOCK_LEAK_AUTO_RESET=1`` 时对「持有线程已退出」的泄漏锁重建底层
   RLock（默认关；重建只对后续 acquire 生效，已阻塞在旧锁上的等待者仍等自身超时）。
5. **有界等锁**（Issue #4295）：``TrackedRLock.acquire()`` 在``前台请求``上下文
   （``path_var`` 非空，即正在服务一个 HTTP 请求）里改用 ``DB_LOCK_ACQUIRE_TIMEOUT_S``
   （默认 5s，0=关闭→回退无界等锁）作为等待预算；预算耗尽抛
   ``LockAcquireTimeout``，由 API 层映射成 **503 + Retry-After**（区别于「上游 VCS
   故障」的 502）。后台线程/批处理与域锁无请求预算，改用
   ``DB_LOCK_BG_ACQUIRE_TIMEOUT_S``（默认 300s，<=0 关闭）作为等待上限；前台显式
   ``foreground_lock_budget(0)`` 或 ``DB_LOCK_ACQUIRE_TIMEOUT_S=0`` 时全局 db_lock
   保持无界等锁，域锁始终受该后台上限约束。
   故障」的 502）。后台线程/批处理无请求上下文 → 保持无界，语义不变。
6. **锁序护栏与死锁归因**（Issue #6711）：带 ``name`` 的锁分「全局 session 锁 /
   域 owner 锁」两族，acquire 时检测跨族嵌套（ABBA 死锁的前置形态）→ 指标 +
   WARNING（``DB_LOCK_ORDER_STRICT=1`` 时抛 ``LockOrderViolation``，供断言测试）；
   持有记录按锁实例区分（``_STATE.locks``），阻塞中的 acquire 登记 ``_WAITING``，
   看门狗据此区分「持有者/等待者/残留记录」并在 wait-for 图成环时报
   ``db_lock deadlock`` ERROR（参与方 + 各自持有/等待的锁名）。

   ⚠️ **派生任务的预算约定**（#2205 复审）：``asyncio.Task`` 创建时复制当前
   ContextVars，请求线程里 ``create_task``/``run_coroutine_threadsafe`` 派生出去的后台
   协程会继承 ``path_var`` 而拿到同一份预算——它们不会有 503 兜底（响应早已发出），
   超预算就是**静默失败**。凡派生协程一律在任务内显式声明预算：
   ``with foreground_lock_budget(0): await payload``（见
   ``src/domains/runtime/issues_center.py::_notify_without_foreground_budget``）。
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import re
import sys
import threading
import time
import traceback
import weakref
from typing import Any

_dbg = logging.getLogger(__name__)

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_WAIT: Any = None
_HOLD: Any = None
_WAITERS: Any = None
_HOLDER: Any = None
_HOLDS: Any = None
_TIMEOUTS: Any = None
_WATCHDOG_HITS_METRIC: Any = None
_HOLD_MAX_HITS: Any = None
_COMPLETE_RETRIES: Any = None
_ORDER_VIOLATIONS: Any = None
_DEADLOCK_METRIC: Any = None

# Issue #4366：持锁上限护栏（默认 5s）。超限只告警 + 计数 + 降级标记，**不 kill**：
# 强制 rollback 会丢 messages 回报形成数据缺口；降级由调用方把幂等追加写改走无锁短事务。
HOLD_MAX_ENV = "DB_LOCK_HOLD_MAX_S"

# 从毫秒到 5 分钟：卡顿现场一次就是 100s 量级，桶要覆盖到
_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)

_SLOW_WAIT_S = float(os.environ.get("DB_LOCK_SLOW_WAIT_S", "2.0") or 2.0)
_SLOW_HOLD_S = float(os.environ.get("DB_LOCK_SLOW_HOLD_S", "2.0") or 2.0)

# ===== 有界等锁预算（Issue #4295）：配置在调用时按 env 现读，便于单测 monkeypatch =====

def hold_max_s() -> float:
    """持锁上限（秒，``DB_LOCK_HOLD_MAX_S``，默认 5；<=0 关闭）。调用时现读。"""
    return _env_float(HOLD_MAX_ENV, 5.0)


# ===== 后台/域锁的有界等锁 =====
# 前台请求的等锁由 DB_LOCK_ACQUIRE_TIMEOUT_S 约束；后台线程与域锁使用
# DB_LOCK_BG_ACQUIRE_TIMEOUT_S 给出的等待上限（<=0 关闭），
# 使一把无人释放的锁只阻塞读者至超时，不会把整条后台链路永久挂死。
# 数值来源 <undecided: 需要最长后台持锁时长测量（生产指标或压测 P99/最大值）>，
# 300s 为占位默认，登记见 docs/issue-4295/pending-values.md。
BG_ACQUIRE_TIMEOUT_ENV = "DB_LOCK_BG_ACQUIRE_TIMEOUT_S"
_BG_ACQUIRE_TIMEOUT_DEFAULT_S = 300.0  # <undecided: pending-values>
# 看门狗自愈：持有者线程已不存在时重建底层锁并打 ERROR；持有者线程仍存活但
# 出现在等锁者列表中（RLock 同线程重入不阻塞，状态不可能成立）只告警不重建，
# 避免存活持有者后续 release() 落到新 RLock 上触发 RuntimeError。
# 确认阈值来源 <undecided: 需要扫描周期与误判容忍度测量>，30s 为占位默认；
# 重建是破坏性操作，默认关闭（仅 DB_LOCK_LEAK_AUTO_RESET=1/true/on/yes 开启），
# 登记见 docs/issue-4295/pending-values.md。
LEAK_AUTO_RESET_ENV = "DB_LOCK_LEAK_AUTO_RESET"
LEAK_CONFIRM_ENV = "DB_LOCK_LEAK_CONFIRM_S"
_LEAK_CONFIRM_DEFAULT_S = 30.0  # <undecided: pending-values>


def bg_acquire_timeout_s() -> float:
    """后台/域锁等锁上限（秒，``DB_LOCK_BG_ACQUIRE_TIMEOUT_S``；<=0 关闭）。"""
    return _env_float(BG_ACQUIRE_TIMEOUT_ENV, _BG_ACQUIRE_TIMEOUT_DEFAULT_S)


def leak_auto_reset_enabled() -> bool:
    """看门狗是否自动重建泄漏锁（``DB_LOCK_LEAK_AUTO_RESET``，默认关）。"""
    raw = str(os.environ.get(LEAK_AUTO_RESET_ENV, "0") or "0").strip().lower()
    return raw in ("1", "true", "on", "yes")


def leak_confirm_s() -> float:
    return _env_float(LEAK_CONFIRM_ENV, _LEAK_CONFIRM_DEFAULT_S)


# ===== 后台任务命名（Issue #4458 B 组）=====
#
# 过去后台线程的 owner 标签是 ``bg:<thread name>``：``asyncio.to_thread`` 派生的
# ThreadPoolExecutor 线程名是 ``asyncio_9`` 这类不透明编号，慢持有日志只能看到
# ``bg:asyncio_9#-``，运维无法判断是哪条后台任务。``background_owner`` 在派生
# 调用外声明任务名，``_owner_key`` 优先取它，产出 ``bg:<job>#<slot>``。
_BG_OWNER: contextvars.ContextVar = contextvars.ContextVar("db_lock_bg_owner", default=None)


@contextlib.contextmanager
def background_owner(job: str, slot: Any = 0):
    """标注这段后台调用的 db_lock 持有者名（Issue #4458）。

    ``asyncio.to_thread`` / ``run_in_executor`` 会复制当前 ContextVar，因此把本
    上下文包在 ``await`` 外侧即可让工作线程里的 ``_owner_key`` 拿到任务名。
    """
    name = f"bg:{(str(job) or 'job').strip()[:40]}#{slot}"
    tok = _BG_OWNER.set(name)
    try:
        yield name
    finally:
        _BG_OWNER.reset(tok)


def owner_kind(owner: str) -> str:
    """owner 归类：``bg`` 后台任务 / ``fg`` 前台请求（Issue #4458 告警维度）。"""
    return "bg" if str(owner or "").startswith("bg:") else "fg"


ACQUIRE_TIMEOUT_ENV = "DB_LOCK_ACQUIRE_TIMEOUT_S"
_ACQUIRE_TIMEOUT_DEFAULT_S = 5.0

# Issue #5439：`tasks complete` 收口路径的锁等待有界退避重试（服务端内部）。
# 一次等锁超预算不再立刻 503，而是在预算内按 1s→2s→4s→8s→16s 退避重试；
# 重试只发生在**获取锁**这一层（进入临界区之前），业务分支不重放。
#
# 预算口径（Issue #5439 QA S1）：``DB_LOCK_COMPLETE_RETRY_BUDGET_S`` 是**整个请求**的
# 剩余锁等待预算，不再是「单次 acquire」——``_self_complete_task_impl`` 会顺序多次取
# db_lock（任务快照 / set_task_signal / late-result / handoff append），若每次 acquire
# 各自重置 30s，多段叠加会逼近网关 ``proxy_read_timeout``。现在由 contextvar 里的
# 请求级状态共享 ``consumed``（只累计实际等锁时长，sleep 不计）并对整请求设**绝对截止**
# ``deadline = 入口时刻 + budget + Σ退避档``；后续 acquire 只吃剩余额度，额度耗尽即
# 退化为一次非阻塞尝试后失败。最坏总耗时 ≈ budget + Σ退避(31s)，默认 30+31≈61s，
# 与 acquire 次数无关，仍远小于网关 300s。
#
# ⚠️ 约束（QA S2）：五档退避全部可达要求 ``DB_LOCK_ACQUIRE_TIMEOUT_S``（单次等锁预算 B）
# 满足 ``5×B < DB_LOCK_COMPLETE_RETRY_BUDGET_S``（默认 5×5s=25s < 30s）。若把 B 调到
# ≥6s，30s 预算在 16s 档前就会被等锁吃光，末档不再触发；提高 B 时必须同步提高总预算。
COMPLETE_RETRY_BUDGET_ENV = "DB_LOCK_COMPLETE_RETRY_BUDGET_S"
_COMPLETE_RETRY_BUDGET_DEFAULT_S = 30.0
_COMPLETE_RETRY_BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 16.0)
# 剩余额度低于该阈值即视作耗尽（防测量抖动残留极小余额触发多余退避）。
_COMPLETE_RETRY_MIN_REMAINING_S = 0.001
# 请求级状态：{"budget": 总锁等待预算, "consumed": 已等锁时长, "deadline": 绝对截止}。
# 名字沿用 *_OVERRIDE 以兼容既有测试/复位代码；存入的是 dict 而非裸 float。
_COMPLETE_RETRY_BUDGET_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar(
    "db_lock_complete_retry_state", default=None)
# 超时 ERROR 日志按 owner 去重（默认 60s）：拥塞窗口里同一 owner 反复超时不再刷屏，
# 指标（grape_db_lock_acquire_timeouts_total）仍逐次累加。
TIMEOUT_LOG_DEDUP_ENV = "DB_LOCK_TIMEOUT_LOG_DEDUP_S"
_TIMEOUT_REPORTED: dict[str, float] = {}
_TIMEOUT_REPORTED_LOCK = threading.Lock()


def _env_float(name: str, default: float) -> float:
    """读浮点 env（缺失/非法 → default）。调用时读，不接受 import 期快照。"""
    try:
        raw = os.environ.get(name, "")
        return float(raw) if str(raw).strip() != "" else float(default)
    except (TypeError, ValueError):
        return float(default)


class LockAcquireTimeout(RuntimeError):
    """前台请求等 db_lock 超出预算（Issue #4295）。

    与"上游 VCS 故障"（502）语义分离：这是**本进程内**锁等待超时，请求可重试，
    API 层统一映射 503 + ``Retry-After``。由 ``TrackedRLock.__enter__``/``acquire``
    在预算耗尽时抛出——抛出点在进入临界区**之前**，所以不存在"没拿到锁却执行了 DB 写"。
    """

    def __init__(self, timeout: float, waited: float, holder: str = "-", owner: str = "-") -> None:
        self.timeout = float(timeout)
        self.waited = float(waited)
        self.holder = holder or "-"
        self.owner = owner or "-"
        super().__init__(
            f"db_lock acquire timed out after {self.timeout:.2f}s "
            f"(waited {self.waited:.2f}s, holder={self.holder}, waiter={self.owner})")


class LockOrderViolation(RuntimeError):
    """全局 session 锁与域 owner 锁互相嵌套（Issue #6711 锁序护栏）。

    生产默认只记指标 + WARNING；``DB_LOCK_ORDER_STRICT=1``（断言测试）时在
    acquire 处直接抛出，进入临界区之前失败，不产生半途写。
    """


# ===== 锁序护栏（Issue #6711）=====
#
# 全局 session_manager.db_lock 与域 owner_lock(*) 互相嵌套即 ABBA 潜在死锁：
# 两线程各持一族锁再等另一族，永久互等。锁序固定为两者**不嵌套**：跨域读须
# 移出域锁（预取），全局锁段须拆开。护栏只区分 global/domain 两族，域间
# （runtime↔mgmt）互嵌不在本护栏范围。
ORDER_STRICT_ENV = "DB_LOCK_ORDER_STRICT"
ORDER_DEDUP_ENV = "DB_LOCK_ORDER_DEDUP_S"
_ORDER_REPORTED: dict[str, float] = {}
_ORDER_REPORTED_LOCK = threading.Lock()

# 等待者登记（Issue #6711）：tid -> {lock, lock_name, owner, since}。
# 一线程同一时刻至多阻塞在一个 acquire 上，故按 tid 单值即可；配合 _STATE 的
# 持有信息构成 wait-for 图，看门狗据此区分「持有者 / 等待者 / 死锁对」。
_WAITING: dict[int, dict] = {}
_WAITING_GUARD = threading.Lock()
_DEADLOCK_REPORTED: dict[str, float] = {}
_DEADLOCK_REPORTED_LOCK = threading.Lock()


def _report_order_violation(held_name: str, acquiring_name: str) -> None:
    """嵌套被检测到：指标 + 去重 WARNING；strict 模式抛 LockOrderViolation。"""
    if _ORDER_VIOLATIONS is not None:
        try:
            _ORDER_VIOLATIONS.labels(**{"from": held_name, "to": acquiring_name}).inc()
        except Exception as _me:  # pragma: no cover - 指标绝不阻断主流程
            _dbg.debug("db_lock order metric failed: %s", _me)
    now = time.perf_counter()
    dedup_s = _env_float(ORDER_DEDUP_ENV, 60.0)
    pair = f"{held_name}->{acquiring_name}"
    emit = False
    with _ORDER_REPORTED_LOCK:
        last = _ORDER_REPORTED.get(pair)
        emit = dedup_s <= 0 or last is None or (now - last) >= dedup_s
        if emit:
            _ORDER_REPORTED[pair] = now
        stale = [k for k, ts in _ORDER_REPORTED.items()
                if (now - ts) >= max(dedup_s, 60.0)]
        for key in stale:
            _ORDER_REPORTED.pop(key, None)
    if emit:
        try:
            _log().warning(
                "db_lock order violation: holding %s while acquiring %s "
                "(global/domain nesting is a deadlock hazard, Issue #6711)",
                held_name, acquiring_name,
                extra={"db_lock_order_from": held_name, "db_lock_order_to": acquiring_name},
            )
        except Exception as _le:  # pragma: no cover
            _dbg.debug("db_lock order log failed: %s", _le)
    if os.environ.get(ORDER_STRICT_ENV, "") == "1":
        raise LockOrderViolation(
            f"db_lock order violation: holding {held_name} while acquiring {acquiring_name}")


def _order_guard(lock: "TrackedRLock") -> None:
    """acquire 前检查本线程已持有的另一族锁（Issue #6711 锁序断言点）。"""
    kind = getattr(lock, "_kind", "")
    if not kind:
        return
    tid = threading.get_ident()
    foreign: list[str] = []
    with _STATE_GUARD:
        st = _STATE.get(tid)
        if not st:
            return
        for held in (st.get("locks") or []):
            held_kind = getattr(held, "_kind", "")
            if held_kind and held_kind != kind and held is not lock:
                foreign.append(held._name or held_kind)
    for name in foreign:
        _report_order_violation(name, lock._name or kind)


def _waiting_snapshot() -> dict[int, dict]:
    with _WAITING_GUARD:
        return dict(_WAITING)


def _request_path() -> str:
    try:
        from src.kernel.config import path_var
        return path_var.get() or ""
    except Exception:
        return ""


# 显式预算覆盖（仅 foreground_lock_budget 使用）：None = 未覆盖（继承 env + path_var 判定），
# 0 = 显式关闭本段预算（即使当前处于 HTTP 请求上下文）。
_BUDGET_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar(
    "db_lock_budget_override", default=None)


def acquire_budget_s() -> float:
    """当前线程的等锁预算（秒）；0 = 无界等锁（旧语义）。

    只有**HTTP 请求线程**（``path_var`` 非空，由 ``src/api/server_common.py`` 对所有
    HTTP 请求设置，含内部触发的长任务端点）受预算约束：后台 sweeper / refresh /
    批处理没有请求上下文，保持原来的无界行为，避免把长任务打成 503。
    ``foreground_lock_budget()`` 可显式覆盖（测试/无请求上下文的前台入口），
    传 0 即在该段内**关闭**预算（区分 None=继承 与 0=关闭）。
    """
    override = _BUDGET_OVERRIDE.get()
    if override is not None:
        return max(0.0, float(override))
    budget = _env_float(ACQUIRE_TIMEOUT_ENV, _ACQUIRE_TIMEOUT_DEFAULT_S)
    if budget <= 0:
        return 0.0
    return budget if _request_path() else 0.0


@contextlib.contextmanager
def foreground_lock_budget(seconds: float | None = None):
    """显式声明"这段代码属于前台路径"（无请求上下文的线程里也可用）。

    - ``seconds=None``（默认）：继承当前预算，不做覆盖；
    - 正数：在本段内用该预算；
    - ``0``：在本段内关闭预算（长任务端点里包一层即可豁免 5s 上限）。

    仅用于测试与极少数无 path_var 的前台入口；常规 HTTP 请求靠 ``path_var`` 自动判定。
    """
    if seconds is None:
        yield acquire_budget_s()
        return
    budget = max(0.0, float(seconds))
    tok = _BUDGET_OVERRIDE.set(budget)
    try:
        yield budget
    finally:
        _BUDGET_OVERRIDE.reset(tok)


def _bg_budget_allowed(lock: "TrackedRLock") -> bool:
    """该次 acquire 是否套用后台有界等锁上限（``DB_LOCK_BG_ACQUIRE_TIMEOUT_S``）。

    前台显式关闭预算（``foreground_lock_budget(0)``）与全局关闭有界等锁
    （``DB_LOCK_ACQUIRE_TIMEOUT_S<=0``）必须保持 spec 的「无界等锁」契约：
    - 域锁（``bound_in_request=False``）始终属于后台有界范围，不受前台预算豁免；
    - 全局 db_lock（``bound_in_request=True``）只在真正无请求上下文的后台线程套用；
      如果进入无界分支且存在预算覆盖，只可能是显式 <=0 关闭；env<=0 则是全局关闭。
    """
    if not lock._bound_in_request:
        return True
    if _BUDGET_OVERRIDE.get() is not None:
        return False
    if _env_float(ACQUIRE_TIMEOUT_ENV, _ACQUIRE_TIMEOUT_DEFAULT_S) <= 0:
        return False
    return True


def _complete_retry_state() -> dict | None:
    """当前请求的收口锁预算状态（无则 None）。"""
    return _COMPLETE_RETRY_BUDGET_OVERRIDE.get()


def complete_retry_budget_s() -> float:
    """``tasks complete`` 收口路径当前请求**剩余**的锁等待预算（秒）；0 = 未启用/已耗尽。

    预算由 ``complete_lock_retry()`` 在入口处解析（env
    ``DB_LOCK_COMPLETE_RETRY_BUDGET_S``，默认 30）后写入请求级状态；本函数只读该
    状态，**不在调用时重读 env**。计入预算的是本请求各次 acquire 的实际等锁耗时
    （``consumed``），退避 sleep 不计。返回的是**整请求剩余额度**，因此后续 acquire
    共享同一预算，不会各段叠加。
    """
    state = _COMPLETE_RETRY_BUDGET_OVERRIDE.get()
    if not state:
        return 0.0
    return max(0.0, float(state.get("budget") or 0.0)
               - float(state.get("consumed") or 0.0))


def _complete_attempt_budget(state: dict | None, budget: float) -> float:
    """本次 acquire 可用的等锁超时：单次预算 / 请求剩余额度 / 绝对截止三者取小。

    请求额度耗尽（返回 0）时调用方仍会做一次非阻塞尝试：锁恰好空闲就成功，否则
    立即失败，避免为已耗尽的请求再等一整个单次预算。
    """
    if not state:
        return float(budget)
    rem = float(state.get("budget") or 0.0) - float(state.get("consumed") or 0.0)
    deadline = state.get("deadline")
    if deadline is not None:
        rem = min(rem, float(deadline) - time.monotonic())
    rem = min(float(budget), max(0.0, rem))
    # 剩余不足 1ms 视作耗尽：避免测量抖动留下的极小余额触发一轮 1~16s 的多余退避。
    return 0.0 if rem < _COMPLETE_RETRY_MIN_REMAINING_S else rem


@contextlib.contextmanager
def complete_lock_retry(seconds: float | None = None):
    """在 ``tasks complete`` 收口路径内启用锁等待有界退避重试（Issue #5439）。

    ``seconds=None``：使用 env 预算（默认 30s，只计实际等锁时长，不含退避 sleep）；
    正数：显式预算；``0``：关闭。预算为**整个请求共享**（``consumed`` 累计），并附
    绝对截止 ``deadline = 入口时刻 + budget + Σ退避档``，使总耗时与 acquire 次数无关。
    重试由 ``TrackedRLock.acquire`` 在剩余预算耗尽前执行，不重放业务分支。
    """
    budget = (_env_float(COMPLETE_RETRY_BUDGET_ENV, _COMPLETE_RETRY_BUDGET_DEFAULT_S)
              if seconds is None else max(0.0, float(seconds)))
    state = {
        "budget": budget,
        "consumed": 0.0,
        "deadline": time.monotonic() + budget + sum(_COMPLETE_RETRY_BACKOFF_S),
    }
    tok = _COMPLETE_RETRY_BUDGET_OVERRIDE.set(state if budget > 0 else None)
    try:
        yield budget
    finally:
        _COMPLETE_RETRY_BUDGET_OVERRIDE.reset(tok)

# thread_ident -> {owner, rid, since, depth, thread, locks, owners}
# locks/owners 与 depth 同步维护：locks 是本线程未释放的 TrackedRLock 实例栈
# （含同锁重入，每 acquire 一项），owners 为对应 acquire 时刻的 owner 标签。
# 看门狗据此知道每条持有记录属于**哪把锁**——「runtime 锁内等全局锁」的线程
# 不会被归因为全局锁的持有者（Issue #6711）。
_STATE: dict[int, dict] = {}
_STATE_GUARD = threading.Lock()
# 进程内所有 TrackedRLock 实例（db_lock 与各域 owner_lock），供看门狗做泄漏自愈。
# 弱引用集合避免已丢弃实例永久累计，fork 子进程也不会让继承实例被强引用钉住。
_INSTANCES: "weakref.WeakSet[TrackedRLock]" = weakref.WeakSet()
# owner -> (holder_child, holds_child)：避免每次 acquire 都走 prometheus 的 label 查找
_CHILD_CACHE: dict[str, tuple] = {}

# 最近一次释放的持锁快照（Issue #4458 A 组）：进程退出记录要能写出
# 「最后持有的是谁的锁、持了多久」。只保留一条，内存 O(1)。
_LAST_HOLD: dict | None = None
# 超预算栈采样按 owner 去重（Issue #4458 B 组）：持有超限的 ERROR 逐次保留，
# 但耗时的栈 dump 在去重窗口内只做一次，避免拥塞窗口里日志/IO 被放大。
HOLD_MAX_LOG_DEDUP_ENV = "DB_LOCK_HOLD_MAX_LOG_DEDUP_S"
_HOLD_MAX_REPORTED: dict[str, float] = {}
_HOLD_MAX_REPORTED_LOCK = threading.Lock()
# 栈采样截断：单帧行宽 + 帧数，避免 ERROR 日志被超长栈淹没。
_STACK_LINE_MAX = 200
_STACK_FRAMES = 12


def _report_fork_under_lock() -> None:
    """fork 发生在他人持锁期间：清状态**之前**先留一条证据（Issue #4295 复审 Optional）。

    边界：本模块只复位**埋点状态**，不重建 ``TrackedRLock._lock``——那把 RLock 的持有
    线程在子进程里已不存在，子进程首次 db_lock 访问可能永久阻塞。若直接把 ``_STATE``
    清空，刚重启的看门狗看不到任何条目，这种死锁比改造前更不可见；因此清空前把继承
    到的持有者打一条 ERROR，留下 fork-under-lock 的现场（owner#rid）。实例级
    ``_hold_tid`` 保留，使 ``DB_LOCK_LEAK_AUTO_RESET=1`` 时看门狗能识别为
    ``owner_thread_dead`` 并按后续 acquire 重建底层锁。

    这里直接读 ``_STATE`` 而**不取** ``_STATE_GUARD``：fork 瞬间这把内部小锁可能正被
    （子进程里已不存在的）线程持有，取它就是死锁；子进程单线程，读字典是安全的。
    """
    try:
        holders = [f"{v.get('owner')}#{v.get('rid')}" for v in _STATE.values()
                   if v.get("depth", 0) > 0]
    except Exception:  # pragma: no cover - 复位路径绝不抛
        return
    if not holders:
        return
    try:
        _log().error(
            "db_lock fork under lock: child inherited %d held entry(s) (%s); "
            "state reset but the underlying RLock is not rebuilt by fork reset "
            "(if DB_LOCK_LEAK_AUTO_RESET=1 the watchdog can rebuild it on "
            "owner_thread_dead); otherwise first db access may block forever",
            len(holders), ", ".join(holders),
            extra={"db_lock_fork_holders": len(holders)},
        )
    except Exception as _le:  # pragma: no cover
        _dbg.debug("db_lock fork-under-lock log failed: %s", _le)


def reset_after_fork() -> None:
    """fork 子进程复位（线程不跨 fork，父进程的线程对象/持锁状态在子进程里全是死对象）。

    不清理会有两个后果：``snapshot()`` 报出没有对应线程的幽灵持有者；看门狗周期
    线程对象仍指向父进程那个已消失的线程，``watchdog_running()``/``start_watchdog()``
    的幂等判断失真，子进程静默无看门狗。守护锁也一并重建——fork 时若有线程正持有
    这把内部小锁，子进程里将永远无法再获取。

    **不立即复位底层 ``TrackedRLock._lock``**（边界）：它不属于埋点状态，fork 复位
    本身不替换调用方已注入的锁对象。fork-under-lock 的现场由 ``_report_fork_under_lock``
    先记 ERROR；实例级持有标记保留，``DB_LOCK_LEAK_AUTO_RESET=1`` 时由看门狗按
    ``owner_thread_dead`` 重建。
    """
    global _STATE_GUARD, _CHILD_CACHE, _WATCHDOG_THREAD, _WATCHDOG_START_LOCK
    global _WATCHDOG_REPORTED_LOCK, _TIMEOUT_REPORTED_LOCK
    global _WAITING_GUARD, _ORDER_REPORTED_LOCK, _DEADLOCK_REPORTED_LOCK
    _report_fork_under_lock()
    _STATE.clear()
    _CHILD_CACHE = {}
    _STATE_GUARD = threading.Lock()
    _TIMEOUT_REPORTED.clear()
    _TIMEOUT_REPORTED_LOCK = threading.Lock()
    _WATCHDOG_REPORTED.clear()
    _WATCHDOG_REPORTED_LOCK = threading.Lock()
    _WAITING.clear()
    _WAITING_GUARD = threading.Lock()
    _ORDER_REPORTED.clear()
    _ORDER_REPORTED_LOCK = threading.Lock()
    _DEADLOCK_REPORTED.clear()
    _DEADLOCK_REPORTED_LOCK = threading.Lock()
    _WATCHDOG_STOP.clear()
    _WATCHDOG_THREAD = None
    _WATCHDOG_START_LOCK = threading.Lock()
    global _LAST_HOLD, _HOLD_MAX_REPORTED, _HOLD_MAX_REPORTED_LOCK
    _LAST_HOLD = None
    _HOLD_MAX_REPORTED = {}
    _HOLD_MAX_REPORTED_LOCK = threading.Lock()


def _children(owner: str):
    ch = _CHILD_CACHE.get(owner)
    if ch is None:
        try:
            ch = (_HOLDER.labels(owner=owner), _HOLDS.labels(owner=owner))
        except Exception:
            return (None, None)
        if len(_CHILD_CACHE) > 2000:  # 兜底：标签爆炸时清空重建
            _CHILD_CACHE.clear()
        _CHILD_CACHE[owner] = ch
    return ch

_NUM_SEG_RE = re.compile(r"[0-9]{2,}")
_HEX_SEG_RE = re.compile(r"[0-9a-fA-F]{8,}")
# 带连字符的 36 位 uuid（runtimes/tasks 等按 id 取详情的热路径）
_UUID_SEG_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _normalize_path(path: str) -> str:
    """把路径里的 id 段（纯数字 / 长 hex / uuid）换成 {id}，保证标签基数有界。"""
    out = []
    for seg in path.split("/"):
        if seg and (_UUID_SEG_RE.fullmatch(seg) or _HEX_SEG_RE.fullmatch(seg)
                    or _NUM_SEG_RE.fullmatch(seg)):
            out.append("{id}")
        else:
            out.append(seg)
    return "/".join(out)


def install(registry: Any) -> None:
    """把 db_lock 指标注册到 prometheus_client CollectorRegistry（幂等）。

    同一 registry 重复调用保持幂等；换一个 registry（测试里常见）则重新绑定各
    collector 并清空 `_CHILD_CACHE` —— 缓存的子 metric 属于上一个 registry，不清空
    会让新 registry 永远读到 0。生产只有一份 registry，行为不受影响。
    """
    global _WAIT, _HOLD, _WAITERS, _HOLDER, _HOLDS, _TIMEOUTS, _WATCHDOG_HITS_METRIC, _HOLD_MAX_HITS, _COMPLETE_RETRIES
    global _ORDER_VIOLATIONS, _DEADLOCK_METRIC
    from prometheus_client import Counter, Gauge, Histogram

    try:
        _WAIT = Histogram(
            "grape_db_lock_wait_seconds",
            "db_lock acquisition wait time (all owners).",
            buckets=_BUCKETS,
            registry=registry,
        )
        _HOLD = Histogram(
            "grape_db_lock_hold_seconds",
            "db_lock hold time per acquisition (all owners).",
            buckets=_BUCKETS,
            registry=registry,
        )
        _WAITERS = Gauge(
            "grape_db_lock_waiters",
            "Threads currently blocked waiting for db_lock.",
            registry=registry,
        )
        _HOLDER = Gauge(
            "grape_db_lock_holder",
            "1 while db_lock is held by this owner, 0 after release.",
            ["owner"],
            registry=registry,
        )
        _HOLDS = Counter(
            "grape_db_lock_holds_total",
            "db_lock acquisitions by owner.",
            ["owner"],
            registry=registry,
        )
        # Issue #4295：前台请求等锁超预算（→ 503）与看门狗命中，按 owner 维度可巡检。
        _TIMEOUTS = Counter(
            "grape_db_lock_acquire_timeouts_total",
            "db_lock bounded acquisitions that ran out of budget (Issue #4295).",
            ["owner"],
            registry=registry,
        )
        _WATCHDOG_HITS_METRIC = Counter(
            "grape_db_lock_watchdog_events_total",
            "db_lock holders reported by the hold watchdog (Issue #4295).",
            ["owner"],
            registry=registry,
        )
        # Issue #4366：持锁超 DB_LOCK_HOLD_MAX_S 的次数（只告警+降级，不 kill）。
        _HOLD_MAX_HITS = Counter(
            "grape_db_lock_hold_max_exceeded_total",
            "db_lock holds that exceeded DB_LOCK_HOLD_MAX_S (Issue #4366).",
            ["owner"],
            registry=registry,
        )
        # Issue #5439：tasks complete 收口路径的锁重试尝试次数（退避层，业务不重放）。
        _COMPLETE_RETRIES = Counter(
            "grape_db_lock_complete_retry_attempts_total",
            "db_lock acquire retry attempts on the tasks complete path (Issue #5439).",
            ["owner"],
            registry=registry,
        )
        # Issue #6711：全局锁↔域锁互相嵌套（锁序违规）次数；死锁环检出次数。
        _ORDER_VIOLATIONS = Counter(
            "grape_db_lock_order_violations_total",
            "db_lock acquisitions nested across the global/domain lock boundary (Issue #6711).",
            ["from", "to"],
            registry=registry,
        )
        _DEADLOCK_METRIC = Counter(
            "grape_db_lock_deadlock_total",
            "db_lock wait-for cycles detected by the watchdog (Issue #6711).",
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return None
    # 子 metric 已绑定到新 registry：旧 registry 的子 metric 缓存必须失效。
    _CHILD_CACHE.clear()


def _owner_key() -> str:
    """当前线程的 owner 标签：请求路径归一化 > 显式后台任务名 > 后台线程名。基数有界。"""
    try:
        from src.kernel.config import path_var
        p = path_var.get() or ""
    except Exception:
        p = ""
    if p:
        return _normalize_path(p)[:80]
    explicit = _BG_OWNER.get()
    if explicit:
        return str(explicit)[:80]
    try:
        name = threading.current_thread().name or "thread"
    except Exception:
        name = "thread"
    return ("bg:" + name)[:80]


def _request_id() -> str:
    try:
        from src.kernel.config import request_id_var
        return request_id_var.get() or "-"
    except Exception:
        return "-"


def _log():
    from src.kernel.config import log
    return log


def _current_holder_desc(lock: Any = None) -> str:
    """当前持锁者描述（owner#rid），无则 '-'。

    ``lock`` 给定时只认**这把锁**的持有者：等另一把锁的线程不再被算作本锁的
    持有者，慢等待/超时日志里的 holder 归因不失真（Issue #6711）。
    """
    with _STATE_GUARD:
        for st in _STATE.values():
            if st.get("depth", 0) <= 0:
                continue
            if lock is not None:
                locks = st.get("locks")
                if isinstance(locks, list) and locks:
                    try:
                        idx = len(locks) - 1 - locks[::-1].index(lock)
                        owners = st.get("owners")
                        owner = (owners[idx] if isinstance(owners, list)
                                and idx < len(owners) else st.get("owner"))
                        return f"{owner}#{st.get('rid')}"
                    except ValueError:
                        continue
                else:
                    continue
            return f"{st.get('owner')}#{st.get('rid')}"
    return "-"


def over_hold_budget(now: float | None = None) -> bool:
    """当前线程是否已持有 db_lock 超过 ``DB_LOCK_HOLD_MAX_S``（Issue #4366）。

    供「幂等追加写」在临界区内判断是否降级为无锁短事务。只读快照，不取锁、不 kill。
    """
    limit = hold_max_s()
    if limit <= 0:
        return False
    now = time.perf_counter() if now is None else float(now)
    tid = threading.get_ident()
    with _STATE_GUARD:
        st = _STATE.get(tid)
        if not st or st.get("depth", 0) <= 0:
            return False
        return (now - float(st.get("since") or now)) >= limit


def _holder_tids_of_lock(lock: Any) -> list[int]:
    """持有 ``lock`` 的线程 tid 列表（wait-for 图的持有侧，Issue #6711）。"""
    out: list[int] = []
    with _STATE_GUARD:
        for tid, st in _STATE.items():
            locks = st.get("locks")
            if isinstance(locks, list) and any(l is lock for l in locks):
                out.append(tid)
    return out


class TrackedRLock:
    """threading.RLock 的埋点替身：接口兼容，额外记录等待/持有并打慢日志。"""

    __slots__ = ("_lock", "_bound_in_request", "_hold_tid", "_hold_depth",
                 "_hold_since", "_wait_since", "_name", "_kind", "__weakref__")

    def __init__(self, bound_in_request: bool = False, name: str = "") -> None:
        """``bound_in_request=True`` = 前台请求里改用有界等锁（Issue #4295）。

        只给**进程级全局 db_lock** 打开：它是把整个进程 DB 访问串起来的单点，无界等待
        会演成 99.9s 持有 → 502。域级 owner_lock 是跨域写的短临界区，保持旧语义。
        ``name``（"session" / "domain:<dom>"）声明锁族身份，锁序护栏与看门狗
        归因据此区分全局锁与域锁（Issue #6711）；缺省为无名锁，不参与断言。
        """
        self._lock = threading.RLock()
        self._bound_in_request = bool(bound_in_request)
        # 当前实际持有本锁的线程（RLock 只有单一持有者，重入按 depth 计数）。
        self._hold_tid: int | None = None
        self._hold_depth = 0
        self._hold_since = 0.0
        # 正在阻塞等本锁的 tid -> 开始等待时刻；持有者出现在其中即状态矛盾（锁泄漏）。
        self._wait_since: dict[int, float] = {}
        with _STATE_GUARD:
            _INSTANCES.add(self)
        self._name = str(name or "")
        if self._name == "session":
            self._kind = "global"
        elif self._name.startswith("domain:"):
            self._kind = "domain"
        else:
            self._kind = ""

    # ---- 兼容 RLock 接口 ----

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        _order_guard(self)
        t0 = time.perf_counter()
        tid = threading.get_ident()
        # 先拍持有者快照：等到了之后再拍就是自己了（初版日志里 waiter==holder）
        holder_before = _current_holder_desc(self)
        tid = threading.get_ident()
        with _WAITING_GUARD:
            _WAITING[tid] = {"lock": self, "lock_name": self._name,
                             "owner": _owner_key(), "since": time.perf_counter()}
        # 显式 timeout（如 acquire(timeout=30)）语义不变：等不到返回 False。
        # 未指定 timeout 时，前台请求上下文（path_var 非空）改用有界等锁预算，
        # 预算耗尽抛 LockAcquireTimeout（进入临界区之前失败 → 无未加锁的 DB 访问）。
        bounded = bool(timeout is None or timeout < 0)
        # blocking=False 不能带 timeout（threading 语义：ValueError），预算只在阻塞等锁时生效
        budget = (acquire_budget_s()
                  if (bounded and blocking and self._bound_in_request) else 0.0)
        state = _complete_retry_state() if budget > 0 else None
        if state is not None and float(state.get("budget") or 0.0) <= 0:
            state = None
        attempt = 0
        lock_waited = 0.0
        if _WAITERS is not None:
            _WAITERS.inc()
        with _STATE_GUARD:
            self._wait_since[tid] = t0
        try:
            if budget > 0 and state is not None:
                # 请求级预算（Issue #5439 S1）：首次尝试即受剩余额度/绝对截止约束；
                # 额度耗尽时超时为 0，退化成一次非阻塞尝试，不再为后续 acquire 重开
                # 一整个预算（这正是多段 acquire 叠加逼近网关超时的根因）。
                _t_attempt = time.perf_counter()
                ok = self._lock.acquire(blocking, _complete_attempt_budget(state, budget))
                _waited_now = time.perf_counter() - _t_attempt
                lock_waited += _waited_now
                state["consumed"] = float(state.get("consumed") or 0.0) + _waited_now
                # 退避只按**等锁时长**收敛剩余预算（sleep 不计），且每档最多一次。
                while (not ok
                       and attempt < len(_COMPLETE_RETRY_BACKOFF_S)
                       and _complete_attempt_budget(state, budget) > 0):
                    delay = _COMPLETE_RETRY_BACKOFF_S[attempt]
                    attempt += 1
                    self._on_retry(attempt, delay, time.perf_counter() - t0,
                                   holder_before)
                    time.sleep(delay)
                    _t_attempt = time.perf_counter()
                    ok = self._lock.acquire(blocking, _complete_attempt_budget(state, budget))
                    _waited_now = time.perf_counter() - _t_attempt
                    lock_waited += _waited_now
                    state["consumed"] = float(state.get("consumed") or 0.0) + _waited_now
            elif budget > 0:
                _t_attempt = time.perf_counter()
                ok = self._lock.acquire(blocking, budget)
                lock_waited += time.perf_counter() - _t_attempt
            elif bounded:
                # 后台线程 / 域锁：受 DB_LOCK_BG_ACQUIRE_TIMEOUT_S 约束（<=0 关闭）。
                # 前台显式关闭预算 / 全局关闭有界等锁时保持无界，不套用后台上限。
                bg_timeout = (bg_acquire_timeout_s()
                              if (blocking and _bg_budget_allowed(self)) else 0.0)
                if bg_timeout > 0:
                    _t_attempt = time.perf_counter()
                    ok = self._lock.acquire(blocking, bg_timeout)
                    lock_waited += time.perf_counter() - _t_attempt
                    if not ok:
                        self._on_bg_timeout(bg_timeout, lock_waited, holder_before)
                else:
                    ok = self._lock.acquire(blocking)
            else:
                ok = self._lock.acquire(blocking, timeout)
        finally:
            with _STATE_GUARD:
                self._wait_since.pop(tid, None)
            with _WAITING_GUARD:
                _WAITING.pop(tid, None)
            if _WAITERS is not None:
                _WAITERS.dec()
        waited = time.perf_counter() - t0
        if ok:
            try:
                self._on_acquired(waited, holder_before)
            except Exception:
                # 埋点失败不能把已到手的锁留在当前线程（否则该锁再无人释放）。
                try:
                    self._lock.release()
                except Exception:
                    pass
                raise
            with _STATE_GUARD:
                if self._hold_depth == 0:
                    self._hold_tid = tid
                    self._hold_since = time.perf_counter()
                self._hold_depth += 1
        elif budget > 0:
            self._on_budget_exhausted(budget, waited, holder_before,
                                      retries=attempt)
        return ok

    def release(self) -> None:
        held = self._on_release_pre()
        self._lock.release()
        with _STATE_GUARD:
            if self._hold_depth > 0:
                self._hold_depth -= 1
                if self._hold_depth == 0:
                    self._hold_tid = None
                    self._hold_since = 0.0
        if held is not None:
            self._on_release_post(held)

    def __enter__(self) -> "TrackedRLock":
        # 有界等锁：预算耗尽时 acquire() 直接抛 LockAcquireTimeout（不返回 False），
        # 因此不会出现「没拿到锁却执行了临界区」。
        if self.acquire() is False:  # pragma: no cover - 仅显式 timeout 路径可能为 False
            raise LockAcquireTimeout(0.0, 0.0, "-", _owner_key())
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    def _is_owned(self) -> bool:  # pymysql/threading 兼容
        return self._lock._is_owned()  # type: ignore[attr-defined]

    # ---- 埋点 ----

    def _on_acquired(self, waited: float, holder_before: str = "-") -> None:
        tid = threading.get_ident()
        owner = _owner_key()
        first = False
        with _STATE_GUARD:
            st = _STATE.get(tid)
            if st is None:
                st = {"owner": owner, "rid": _request_id(), "tid": tid,
                      "since": time.perf_counter(), "depth": 0,
                      "thread": threading.current_thread(),
                      "locks": [], "owners": []}
                _STATE[tid] = st
            locks = st.get("locks")
            if not isinstance(locks, list):
                # 旧形态条目（fork 残留/外部构造）：退化为只计深度。
                st["depth"] += 1
                first = st["depth"] == 1
            else:
                locks.append(self)
                owners = st.get("owners")
                if not isinstance(owners, list):
                    owners = []
                    st["owners"] = owners
                owners.append(owner)
                st["depth"] = len(locks)
                first = st["depth"] == 1
        if waited >= _SLOW_WAIT_S:
            try:
                _log().warning(
                    "db_lock slow wait: waited=%.2fs waiter=%s holder=%s",
                    waited, f"{st['owner']}#{st['rid']}", holder_before,
                    extra={"db_lock_waited_s": round(waited, 3),
                           "db_lock_holder": holder_before},
                )
            except Exception as _le:
                _dbg.debug("db_lock slow-wait log failed: %s", _le)
        if first:
            if _WAIT is not None:
                try:
                    _WAIT.observe(waited)
                except Exception as _me:
                    _dbg.debug("db_lock wait metric failed: %s", _me)
            if _HOLDER is not None:
                try:
                    _hc, _kc = _children(st["owner"])
                    if _hc is not None:
                        _hc.set(1)
                    if _kc is not None:
                        _kc.inc()
                except Exception as _me:
                    _dbg.debug("db_lock holder metric failed: %s", _me)

    def _on_retry(self, attempt: int, delay: float, waited: float,
                  holder_before: str) -> None:
        """收口路径等锁超预算后的一次有界退避重试（Issue #5439）。"""
        owner = _owner_key()
        if _COMPLETE_RETRIES is not None:
            try:
                _COMPLETE_RETRIES.labels(owner=owner).inc()
            except Exception as _me:  # pragma: no cover - 指标绝不阻断主流程
                _dbg.debug("db_lock complete retry metric failed: %s", _me)
        _dbg.info(
            "db_lock acquire retry: attempt=%s delay=%.1fs waited=%.2fs "
            "waiter=%s holder=%s",
            attempt, delay, waited, f"{owner}#{_request_id()}", holder_before)

    def _on_budget_exhausted(self, budget: float, waited: float, holder_before: str,
                             retries: int = 0) -> None:
        """前台请求等锁超预算：记指标 + ERROR（按 owner 去重），然后抛 LockAcquireTimeout。

        ``retries`` = 本次已执行的退避重试次数，写入 ERROR 日志与 ``extra``
        （``db_lock_retries``）——拥塞复盘时能直接看到耗尽前试过几档退避。

        指标逐次累加（拥塞窗口的真实次数必须保留）；ERROR 日志按 owner
        ``DB_LOCK_TIMEOUT_LOG_DEDUP_S``（默认 60s）去重，与看门狗口径一致——
        648 次 499 的窗口里同一 owner 反复超时不至于把日志刷爆。

        等待时长同样进 ``grape_db_lock_wait_seconds``：spec §4 用「1h 累计等待
        ≤1,000s」做上线验收，而被改成 503 的等待（每次都 ≥预算）若只在
        ``_on_acquired`` 里 observe，等于把最长的那些等待整体漏掉，指标会系统性
        低估拥塞（Issue #4295 第 2 轮复审 Optional）。
        """
        owner = _owner_key()
        if _TIMEOUTS is not None:
            try:
                _TIMEOUTS.labels(owner=owner).inc()
            except Exception as _me:  # pragma: no cover - 指标绝不阻断主流程
                _dbg.debug("db_lock timeout metric failed: %s", _me)
        if _WAIT is not None:
            try:
                _WAIT.observe(waited)
            except Exception as _me:  # pragma: no cover - 同上
                _dbg.debug("db_lock wait metric failed: %s", _me)
        now = time.perf_counter()
        dedup_s = _env_float(TIMEOUT_LOG_DEDUP_ENV, 60.0)
        with _TIMEOUT_REPORTED_LOCK:
            last = _TIMEOUT_REPORTED.get(owner)
            emit = dedup_s <= 0 or last is None or (now - last) >= dedup_s
            if emit:
                _TIMEOUT_REPORTED[owner] = now
            stale = [k for k, ts in _TIMEOUT_REPORTED.items() if (now - ts) >= max(dedup_s, 60.0)]
            for key in stale:
                _TIMEOUT_REPORTED.pop(key, None)
        if emit:
            try:
                _log().error(
                    "db_lock acquire timeout: budget=%.2fs waited=%.2fs retries=%d "
                    "waiter=%s holder=%s",
                    budget, waited, retries, f"{owner}#{_request_id()}", holder_before,
                    extra={"db_lock_waited_s": round(waited, 3),
                           "db_lock_holder": holder_before,
                           "db_lock_budget_s": round(budget, 3),
                           "db_lock_retries": int(retries)},
                )
            except Exception as _le:  # pragma: no cover
                _dbg.debug("db_lock timeout log failed: %s", _le)
        else:
            _dbg.debug("db_lock acquire timeout suppressed for owner=%s (dedup %.1fs)",
                       owner, dedup_s)
        raise LockAcquireTimeout(budget, waited, holder_before, owner)

    def _on_bg_timeout(self, timeout: float, waited: float, holder_before: str) -> None:
        """后台/域锁等锁超过 ``DB_LOCK_BG_ACQUIRE_TIMEOUT_S``：记指标 + ERROR 后抛超时。

        与前台 ``_on_budget_exhausted`` 同构，只是触发者是后台有界等待而非请求预算。
        """
        owner = _owner_key()
        if _TIMEOUTS is not None:
            try:
                _TIMEOUTS.labels(owner=owner).inc()
            except Exception as _me:  # pragma: no cover
                _dbg.debug("db_lock bg timeout metric failed: %s", _me)
        try:
            _log().error(
                "db_lock background acquire timeout: timeout=%.2fs waited=%.2fs "
                "waiter=%s holder=%s (bounded wait; lock may be leaked)",
                timeout, waited, f"{owner}#{_request_id()}", holder_before,
                extra={"db_lock_waited_s": round(waited, 3),
                       "db_lock_holder": holder_before,
                       "db_lock_bg_timeout_s": round(timeout, 3)},
            )
        except Exception as _le:  # pragma: no cover
            _dbg.debug("db_lock bg timeout log failed: %s", _le)
        raise LockAcquireTimeout(timeout, waited, holder_before, owner)

    def _on_release_pre(self):
        """释放前置：只做计数递减；真正 release 成功后再记时长。"""
        tid = threading.get_ident()
        with _STATE_GUARD:
            st = _STATE.get(tid)
            if st is None:
                return None
            locks = st.get("locks")
            if isinstance(locks, list) and self in locks:
                # RLock 释放不要求严格栈序（允许先释放早持有的锁）：每次 release
                # 撤掉本锁**最后一次** acquire 的记录，depth 与 locks 长度保持一致。
                idx = len(locks) - 1 - locks[::-1].index(self)
                locks.pop(idx)
                owners = st.get("owners")
                if isinstance(owners, list) and idx < len(owners):
                    owners.pop(idx)
                st["depth"] = len(locks)
            else:
                st["depth"] -= 1
            if st["depth"] > 0:
                return None
            _STATE.pop(tid, None)
            return (time.perf_counter() - st["since"], st)

    def _on_release_post(self, held_payload) -> None:
        global _LAST_HOLD
        held, st = held_payload
        # Issue #4458 A 组：留一份「最后持锁」快照给退出记录（O(1)，不含栈）。
        with _STATE_GUARD:
            _LAST_HOLD = {"owner": st.get("owner") or "-", "rid": st.get("rid") or "-",
                          "held_s": round(held, 3),
                          "owner_kind": owner_kind(st.get("owner") or ""),
                          "current": False}
        if _HOLD is not None:
            _HOLD.observe(held)
        if _HOLDER is not None:
            try:
                _hc, _kc = _children(st["owner"])
                if _hc is not None:
                    _hc.set(0)
            except Exception as _me:
                _dbg.debug("db_lock holder metric failed: %s", _me)
        if held >= _SLOW_HOLD_S:
            try:
                _log().warning(
                    "db_lock slow hold: held=%.2fs owner=%s",
                    held, f"{st['owner']}#{st['rid']}",
                    extra={"db_lock_held_s": round(held, 3),
                           "db_lock_owner": st["owner"]},
                )
            except Exception as _le:
                _dbg.debug("db_lock slow-hold log failed: %s", _le)
        # Issue #4366：持有上限护栏——超限 ERROR + 计数 + 降级标记（release 后该线程
        # 的幂等追加写可走无锁短事务）。不 rollback、不 kill，避免丢 messages 回报。
        limit = hold_max_s()
        if limit > 0 and held >= limit:
            if _HOLD_MAX_HITS is not None:
                try:
                    _HOLD_MAX_HITS.labels(owner=st["owner"]).inc()
                except Exception as _me:  # pragma: no cover
                    _dbg.debug("db_lock hold-max metric failed: %s", _me)
            # Issue #4458 B 组：超预算 ERROR 逐次保留（计数必须真实），持有点栈采样
            # 按 owner 在 DB_LOCK_HOLD_MAX_LOG_DEDUP_S（默认 60s）内只 dump 一次。
            now = time.perf_counter()
            dedup_s = _env_float(HOLD_MAX_LOG_DEDUP_ENV, 60.0)
            with _HOLD_MAX_REPORTED_LOCK:
                last = _HOLD_MAX_REPORTED.get(st["owner"])
                sample = dedup_s <= 0 or last is None or (now - last) >= dedup_s
                if sample:
                    _HOLD_MAX_REPORTED[st["owner"]] = now
                stale = [k for k, ts in _HOLD_MAX_REPORTED.items()
                         if (now - ts) >= max(dedup_s, 60.0)]
                for key in stale:
                    _HOLD_MAX_REPORTED.pop(key, None)
            stack = _sampled_holder_stack(st.get("tid")) if sample else []
            try:
                _log().error(
                    "db_lock hold max exceeded: held=%.2fs limit=%.2fs owner=%s "
                    "owner_kind=%s (degraded, not killed; idempotent appends may bypass lock)"
                    "%s",
                    held, limit, f"{st['owner']}#{st['rid']}", owner_kind(st["owner"]),
                    ("\nholder_stack=\n" + "\n".join(stack)) if stack else "",
                    extra={"db_lock_held_s": round(held, 3),
                           "db_lock_hold_max_s": round(limit, 3),
                           "db_lock_owner": st["owner"],
                           "db_lock_owner_kind": owner_kind(st["owner"]),
                           "db_lock_degraded": True,
                           "db_lock_stack_sampled": bool(stack),
                           "db_lock_holder_stack": stack},
                )
            except Exception as _le:
                _dbg.debug("db_lock hold-max log failed: %s", _le)


def snapshot() -> list[dict]:
    """当前持锁线程快照（调试/测试用）。"""
    with _STATE_GUARD:
        return [dict(v) for v in _STATE.values() if v.get("depth", 0) > 0]


# ===== 分段持锁（Issue #4458 B 组）=====
#
# 长后台任务（批量 DELETE / 整列重写）过去在一个 ``with db_lock:`` 里从头跑到尾，
# 一次持锁 100s 级（2026-11-26 ``bg:asyncio_9`` held=102.83s）。本上下文只包一个
# 分段：段间**释放**锁，前台请求得以插空；配合调用方的游标/分批，语义可续跑且幂等。
@contextlib.contextmanager
def segmented_hold(lock, *, job: str, segment: int, budget_s: float | None = None):
    """持锁执行一个分段，退出上下文即释放（Issue #4458 B 组）。

    ``budget_s`` 仅为声明性记录（>0 时若本段超预算由 ``hold_max`` 护栏照常告警）；
    分段本身保证**跨段不连续持锁**，长任务不会把前台堵满一个持有周期。
    """
    with background_owner(job, segment):
        with lock:
            yield segment


def run_in_segments(lock, items, handler, *, job: str,
                    segment_size: int = 200) -> int:
    """按 ``segment_size`` 分批持锁处理 ``items``（可迭代），返回处理条数。

    每批单独 acquire/release：批间让出锁，长任务对前台的阻塞上界从「全量时长」
    降为「单批时长」。``handler`` 收到一个批次的列表，需自身幂等（可重跑）。
    """
    size = max(1, int(segment_size))
    batches = 0
    count = 0
    batch: list = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            batches += 1
            with segmented_hold(lock, job=job, segment=batches):
                handler(batch)
            count += len(batch)
            batch = []
    if batch:
        batches += 1
        with segmented_hold(lock, job=job, segment=batches):
            handler(batch)
        count += len(batch)
    return count

# ===== 持有中看门狗（Issue #4295）=====
#
# 慢持有日志只在 release 之后才出现（见 ``_on_release_post``）：一次 99.9s 的持有，
# 日志要等 100s 后才落地，且当时已无法还原"卡在哪一行"。看门狗在持有**期间**按周期
# 扫 ``snapshot()``，超阈值立即 ERROR + dump 持锁线程栈（``sys._current_frames()``），
# 并按 owner 60s 去重避免日志风暴。
#
# 硬约束：看门狗**绝不获取 db_lock**，只读 ``_STATE`` 快照（_STATE_GUARD 为独立小锁）。

WATCHDOG_HOLD_ENV = "DB_LOCK_WATCHDOG_HOLD_S"
WATCHDOG_PERIOD_ENV = "DB_LOCK_WATCHDOG_S"
WATCHDOG_DEDUP_ENV = "DB_LOCK_WATCHDOG_DEDUP_S"
_WATCHDOG_STACK_FRAMES = 15


_SAMPLE_SINKS: list = []


def register_sample_sink(fn) -> None:
    """注册采样回调（幂等：同一函数只注册一次）。"""
    if fn not in _SAMPLE_SINKS:
        _SAMPLE_SINKS.append(fn)


def clear_sample_sinks() -> None:
    """清空采样回调（测试用）。"""
    _SAMPLE_SINKS.clear()


def _sample_service() -> str:
    """采样归属的进程标签（``GRAPE_PROCESS_ROLE``，缺省 mgmt）。"""
    return (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower() or "mgmt"


def _emit_hold_sample(owner: str, rid: str, held: float, depth: int) -> None:
    if not _SAMPLE_SINKS:
        return
    from datetime import datetime, timezone
    sample = {
        "owner": str(owner or "-"),
        "rid": str(rid or "-"),
        "held_s": round(float(held), 3),
        "depth": int(depth or 1),
        "service": _sample_service(),
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    for fn in list(_SAMPLE_SINKS):
        try:
            fn(sample)
        except Exception as _se:
            _dbg.debug("db_lock hold sample sink failed: %s", _se)


_WATCHDOG_THREAD: threading.Thread | None = None
_WATCHDOG_STOP = threading.Event()
_WATCHDOG_START_LOCK = threading.Lock()
# owner -> 上次上报的 perf_counter；同 owner 在去重窗口内不重复上报
_WATCHDOG_REPORTED: dict[str, float] = {}
# 去重映射的读写锁：看门狗线程与显式调用 watchdog_scan() 的线程可能并发
_WATCHDOG_REPORTED_LOCK = threading.Lock()


def watchdog_hold_s() -> float:
    return _env_float(WATCHDOG_HOLD_ENV, 5.0)


def watchdog_period_s() -> float:
    return _env_float(WATCHDOG_PERIOD_ENV, 1.0)


def watchdog_dedup_s() -> float:
    return _env_float(WATCHDOG_DEDUP_ENV, 60.0)


def _truncate_stack(stack: list[str], *, frames: int = _STACK_FRAMES,
                    line_max: int = _STACK_LINE_MAX) -> list[str]:
    """截断栈采样（帧数 + 单帧行宽），防止超长栈把 ERROR 日志撑爆。"""
    out = []
    for line in (stack or [])[-frames:]:
        text = str(line).rstrip("\n")
        out.append(text[:line_max] + ("…" if len(text) > line_max else ""))
    return out


def _sampled_holder_stack(tid: Any) -> list[str]:
    """当前线程栈（截断后），供超预算 ERROR 附带持有点栈线索。"""
    return _truncate_stack(_holder_stack(tid, limit=_STACK_FRAMES))


def last_hold_snapshot() -> dict | None:
    """最近一次（或当前正在进行）的持锁快照（Issue #4458 A 组退出记录用）。

    - 有线程正持有：返回持有最久的那条（``current=True``），退出时若被信号打断，
      能记录「退出时仍持着谁的锁」；
    - 否则返回最近一次已释放的持有（``current=False``），含 owner/held_s/rid。
    """
    now = time.perf_counter()
    with _STATE_GUARD:
        held = [dict(v) for v in _STATE.values() if v.get("depth", 0) > 0]
        if held:
            st = max(held, key=lambda v: now - float(v.get("since") or now))
            return {"owner": st.get("owner") or "-", "rid": st.get("rid") or "-",
                    "held_s": round(now - float(st.get("since") or now), 3),
                    "owner_kind": owner_kind(st.get("owner") or ""), "current": True}
        if _LAST_HOLD:
            return dict(_LAST_HOLD)
    return None


def _holder_stack(tid: Any, limit: int = _WATCHDOG_STACK_FRAMES) -> list[str]:
    """持锁线程的栈（最后 limit 帧）。线程已退出/无 frame → 单行占位，不抛异常。"""
    try:
        frame = sys._current_frames().get(int(tid))
    except Exception:  # pragma: no cover - 非法 tid
        frame = None
    if frame is None:
        return ["<holder-frame-unavailable>"]
    try:
        return [ln.rstrip("\n") for ln in traceback.format_stack(frame)[-limit:]]
    except Exception as _e:  # pragma: no cover
        return [f"<stack-dump-failed: {_e}>"]


def leaked_lock_snapshot(now: float | None = None) -> list[dict]:
    """列出状态矛盾（锁已泄漏）的 TrackedRLock 实例。

    判定依据是持有者线程已不存在（线程退出前没释放，或从 fork 之前的父进程继承），
    或持有者自己又阻塞在等同一把锁超过 ``DB_LOCK_LEAK_CONFIRM_S``——RLock 同线程
    重入不会阻塞，这种状态不可能成立，仅作告警线索，不触发重建。
    """
    now = time.perf_counter() if now is None else float(now)
    alive = {t.ident for t in threading.enumerate() if t.ident is not None}
    confirm_s = leak_confirm_s()
    out: list[dict] = []
    with _STATE_GUARD:
        insts = list(_INSTANCES)
    for inst in insts:
        with _STATE_GUARD:
            depth = inst._hold_depth
            tid = inst._hold_tid
            since = inst._hold_since
            wait_since = inst._wait_since.get(tid) if tid is not None else None
        if depth <= 0 or tid is None:
            continue
        held = now - float(since or now)
        if tid not in alive:
            out.append({"lock": inst, "tid": tid, "held_s": round(held, 3),
                        "reason": "owner_thread_dead"})
        elif wait_since is not None and (now - float(wait_since)) >= confirm_s:
            out.append({"lock": inst, "tid": tid, "held_s": round(held, 3),
                        "reason": "owner_waiting_same_lock"})
    return out


def _reset_leaked_lock(inst: "TrackedRLock", info: dict) -> None:
    """重建持有线程已退出的泄漏锁；存活持有者只告警不重建。"""
    reason = info.get("reason")
    tid = info.get("tid")
    if reason != "owner_thread_dead":
        try:
            _log().error(
                "db_lock watchdog: leaked-state anomaly NOT rebuilt (reason=%s owner_tid=%s "
                "held=%.2fs); live owner must release via normal path",
                reason, tid, float(info.get("held_s") or 0.0),
                extra={"db_lock_leak_not_rebuilt": True, "db_lock_leak_reason": reason,
                       "db_lock_holder_tid": tid},
            )
        except Exception as _le:  # pragma: no cover
            _dbg.debug("db_lock leak anomaly log failed: %s", _le)
        return
    with _STATE_GUARD:
        held_depth = int(inst._hold_depth or 0)
        inst._lock = threading.RLock()
        inst._hold_tid = None
        inst._hold_depth = 0
        inst._hold_since = 0.0
        inst._wait_since.clear()
        if tid is not None and held_depth > 0:
            st = _STATE.get(tid)
            if st is not None:
                depth = int(st.get("depth") or 0) - held_depth
                if depth <= 0:
                    _STATE.pop(tid, None)
                else:
                    st["depth"] = depth
    try:
        _log().error(
            "db_lock watchdog: leaked lock reset (reason=%s owner_tid=%s held=%.2fs); "
            "underlying RLock rebuilt for subsequent acquires only; threads already "
            "waiting on the old lock stay on it until their own timeout",
            reason, tid, float(info.get("held_s") or 0.0),
            extra={"db_lock_leak_reset": True, "db_lock_leak_reason": reason,
                   "db_lock_holder_tid": tid},
        )
    except Exception as _le:  # pragma: no cover
        _dbg.debug("db_lock leak reset log failed: %s", _le)


def _detect_deadlock_cycles(now: float) -> list[dict]:
    """wait-for 图找环：持有者互相等待即真死锁，显式报出参与方（Issue #6711）。

    等待侧来自 ``_WAITING``（acquire 阻塞中的线程），持有侧来自
    ``_STATE.locks``；环按参与方 tid 集合去重。
    """
    waiting = _waiting_snapshot()
    if not waiting:
        return []
    edges: dict[int, list[int]] = {}
    for tid, w in waiting.items():
        holders = [h for h in _holder_tids_of_lock(w.get("lock")) if h != tid]
        if holders:
            edges[tid] = holders
    if not edges:
        return []
    found: dict[str, tuple] = {}
    for start in list(edges):
        path: list[int] = []
        on_path: set[int] = set()

        def _dfs(node: int) -> None:
            on_path.add(node)
            path.append(node)
            for nxt in edges.get(node, ()):
                if nxt in on_path:
                    cyc = tuple(path[path.index(nxt):])
                    sig = ",".join(str(t) for t in sorted(cyc))
                    if sig not in found:
                        found[sig] = cyc
                elif nxt not in path:
                    _dfs(nxt)
            path.pop()
            on_path.discard(node)

        _dfs(start)
    reported: list[dict] = []
    for sig, cyc in found.items():
        with _DEADLOCK_REPORTED_LOCK:
            if sig in _DEADLOCK_REPORTED:
                continue
            _DEADLOCK_REPORTED[sig] = now
        reported.append({"participants": list(cyc), "signature": sig})
    return reported


def _deadlock_metric_inc() -> None:
    if _DEADLOCK_METRIC is not None:
        try:
            _DEADLOCK_METRIC.inc()
        except Exception as _me:  # pragma: no cover
            _dbg.debug("db_lock deadlock metric failed: %s", _me)


def _report_deadlock(cycle_participants: list[int]) -> None:
    """死锁 ERROR：每参与方一条（持有锁名集合 + 等待锁名），签名 60s 去重由调用方负责。"""
    lines = []
    for tid in cycle_participants:
        with _STATE_GUARD:
            st = dict(_STATE.get(tid) or {})
        with _WAITING_GUARD:
            w = dict(_WAITING.get(tid) or {})
        held_names = []
        for lk in (st.get("locks") or []):
            nm = getattr(lk, "_name", "") or repr(lk)
            if nm not in held_names:
                held_names.append(nm)
        lines.append(
            f"tid={tid} owner={st.get('owner') or w.get('owner') or '-'}"
            f" holds=[{','.join(held_names)}]"
            f" waiting_on={w.get('lock_name') or '-'}"
            f" held_s={round(time.perf_counter() - float(st.get('since') or time.perf_counter()), 2)}")
    _deadlock_metric_inc()
    try:
        _log().error(
            "db_lock deadlock detected: threads mutually blocked on db locks "
            "(Issue #6711): %s", " | ".join(lines),
            extra={"db_lock_deadlock": True,
                   "db_lock_deadlock_participants": len(cycle_participants)},
        )
    except Exception as _le:  # pragma: no cover
        _dbg.debug("db_lock deadlock log failed: %s", _le)


def _purge_residual_holders_with_log() -> None:
    """清掉持有者线程已退出的残留记录并对条数留 WARNING（Issue #6711）。

    线程对象随 acquire 存入持有记录：线程已死而记录仍在（tid 复用前的窗口），
    看门狗会把幽灵报成持有者。只清 thread 存在且 !is_alive() 的记录——缺
    thread 键的旧形态记录（fork 残留/外部构造）交给 reset_after_fork。
    """
    removed = 0
    with _STATE_GUARD:
        for tid in [k for k, v in _STATE.items() if v.get("depth", 0) > 0]:
            thread = _STATE[tid].get("thread")
            if thread is not None and not thread.is_alive():
                _STATE.pop(tid, None)
                removed += 1
    if not removed:
        return
    try:
        _log().warning(
            "db_lock watchdog: %d residual holder entry(s) removed "
            "(holder thread exited without release, Issue #6711)", removed,
            extra={"db_lock_residual_cleaned": removed},
        )
    except Exception as _le:  # pragma: no cover
        _dbg.debug("db_lock residual log failed: %s", _le)


def _lock_names_of(st: dict) -> list[str]:
    """持有记录 ``locks`` 里的锁名集合（去重，无名锁不列出）。"""
    names: list[str] = []
    for lk in (st.get("locks") or []):
        nm = getattr(lk, "_name", "") or ""
        if nm and nm not in names:
            names.append(nm)
    return names


def _report_overhold(st: dict, held: float, now: float, dedup_s: float,
                     waiting: dict) -> dict | None:
    """单条超阈值持有上报：owner 去重后打 ERROR（含持锁栈与等待标注），返回 hit。

    ``waiting`` 为 ``_WAITING`` 快照；命中线程同时在等锁时 hit 带 ``waiting_on``
    ——持有者同时是等待者即死锁参与方，不会被平铺报成单纯的持有者
    （Issue #6711）。窗口内已上报过的 owner 返回 None。
    """
    owner = str(st.get("owner") or "-")
    with _WATCHDOG_REPORTED_LOCK:
        last = _WATCHDOG_REPORTED.get(owner)
        if last is not None and (now - last) < dedup_s:
            return None
        _WATCHDOG_REPORTED[owner] = now
    stack = _holder_stack(st.get("tid"))
    wait = waiting.get(st.get("tid")) or {}
    lock_names = _lock_names_of(st)
    hit = {"owner": owner, "rid": st.get("rid") or "-", "held_s": round(held, 3),
           "depth": st.get("depth", 1), "tid": st.get("tid"), "stack": stack,
           "locks": lock_names, "waiting_on": str(wait.get("lock_name") or ""),
           "waiting_owner": str(wait.get("owner") or "")}
    if _WATCHDOG_HITS_METRIC is not None:
        try:
            _WATCHDOG_HITS_METRIC.labels(owner=owner).inc()
        except Exception as _me:  # pragma: no cover
            _dbg.debug("db_lock watchdog metric failed: %s", _me)
    try:
        _log().error(
            "db_lock watchdog: held=%.2fs owner=%s#%s depth=%s locks=%s "
            "waiting_on=%s holder_stack=\n%s",
            held, owner, st.get("rid") or "-", st.get("depth", 1),
            ",".join(lock_names) or "-", hit["waiting_on"] or "-",
            "\n".join(stack),
            extra={"db_lock_held_s": round(held, 3), "db_lock_owner": owner,
                   "db_lock_holder_tid": st.get("tid"),
                   "db_lock_holder_locks": lock_names,
                   "db_lock_waiting_on": hit["waiting_on"]},
        )
    except Exception as _le:  # pragma: no cover
        _dbg.debug("db_lock watchdog log failed: %s", _le)
    return hit


def _prune_dedup_table(table: dict, guard: threading.Lock, now: float,
                       dedup_s: float) -> None:
    """裁剪去重表：窗口取 ``max(dedup_s, 60s)``（Issue #6711 与超时日志路径同口径）。

    恒定裁剪而非仅 ``dedup_s > 0`` 时裁剪：``DB_LOCK_WATCHDOG_DEDUP_S=0``（关闭
    去重）下表只增不减；owner 基数有界，影响小，但各去重路径口径必须一致。
    """
    with guard:
        for key in [k for k, ts in table.items()
                    if (now - ts) >= max(dedup_s, 60.0)]:
            table.pop(key, None)


def watchdog_scan(now: float | None = None) -> list[dict]:
    """单次扫描：对持有超阈值的 owner 打 ERROR + 持锁栈，返回本次上报记录（测试用）。

    每条上报携带 ``locks``（该线程持有哪些锁）与 ``waiting_on``（它此刻在等
    谁）；扫描同时清掉线程已死的残留持有记录并做 wait-for 环检测
    （``db_lock deadlock`` ERROR）。
    """
    hold_s = watchdog_hold_s()
    dedup_s = watchdog_dedup_s()
    now = time.perf_counter() if now is None else float(now)
    if leak_auto_reset_enabled():
        try:
            for _info in leaked_lock_snapshot(now):
                _reset_leaked_lock(_info["lock"], _info)
        except Exception as _e:  # pragma: no cover - 自愈失败不阻断看门狗
            _dbg.debug("db_lock leak scan failed: %s", _e)
    if hold_s <= 0:  # 0/负数 = 持有阈值告警关闭（残留清理仍执行，Issue #6711）
        _purge_residual_holders_with_log()
        return []
    _purge_residual_holders_with_log()
    waiting = _waiting_snapshot()
    hits = [hit for st in snapshot()
            if (held := now - float(st.get("since") or now)) >= hold_s
            and (hit := _report_overhold(st, held, now, dedup_s, waiting))]
    for cyc in _detect_deadlock_cycles(now):
        _report_deadlock(cyc["participants"])
    _prune_dedup_table(_WATCHDOG_REPORTED, _WATCHDOG_REPORTED_LOCK, now, dedup_s)
    _prune_dedup_table(_DEADLOCK_REPORTED, _DEADLOCK_REPORTED_LOCK, now, dedup_s)
    return hits


def _watchdog_loop() -> None:
    while not _WATCHDOG_STOP.is_set():
        period = watchdog_period_s()
        if period <= 0:
            return
        try:
            watchdog_scan()
        except Exception as _e:  # pragma: no cover - 看门狗自身绝不制造故障
            _dbg.debug("db_lock watchdog scan failed: %s", _e)
        _WATCHDOG_STOP.wait(period)


def watchdog_running() -> bool:
    t = _WATCHDOG_THREAD
    return bool(t is not None and t.is_alive())


def start_watchdog() -> bool:
    """启动看门狗（幂等；``DB_LOCK_WATCHDOG_S`` <= 0 时不启动）。

    ``DB_LOCK_WATCHDOG_HOLD_S`` <= 0 只关闭持有阈值告警；若泄漏自愈开启，
    看门狗仍启动以执行自愈扫描。
    """
    global _WATCHDOG_THREAD
    if watchdog_period_s() <= 0:
        return False
    if watchdog_hold_s() <= 0 and not leak_auto_reset_enabled():
        return False
    with _WATCHDOG_START_LOCK:
        if watchdog_running():
            return False
        _WATCHDOG_STOP.clear()
        t = threading.Thread(target=_watchdog_loop, name="db_lock_watchdog", daemon=True)
        _WATCHDOG_THREAD = t
        t.start()
        return True


def stop_watchdog(timeout: float = 2.0) -> None:
    """停止看门狗（测试/优雅退出用）。"""
    global _WATCHDOG_THREAD
    _WATCHDOG_STOP.set()
    t = _WATCHDOG_THREAD
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    with _WATCHDOG_START_LOCK:
        if _WATCHDOG_THREAD is t:
            _WATCHDOG_THREAD = None


def _after_fork_in_child() -> None:
    """fork 子进程：复位继承来的死状态并重新拉起看门狗（``--preload`` 形态）。

    看门狗是线程、线程不跨 fork：只在 import 期启动时，gunicorn ``--preload`` 等
    「先 import 后 fork」部署下 worker 既没有看门狗线程、``_STATE`` 也是空的，
    看门狗会静默失效。``os.register_at_fork(after_in_child=...)`` 让每个 fork 出来的
    子进程按幂等路径自己拉起一只。
    """
    try:
        reset_after_fork()
        start_watchdog()
    except Exception:  # pragma: no cover - fork 钩子绝不阻断子进程启动
        _dbg.debug("db_lock watchdog restart after fork failed", exc_info=True)


if hasattr(os, "register_at_fork"):  # POSIX（Linux/macOS）
    os.register_at_fork(after_in_child=_after_fork_in_child)
