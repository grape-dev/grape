"""发码发送闸——进程内熔断 + in-flight 上限（Issue #7042）。

背景：``beta-apply/send-code`` 与 auth 各发码入口的发信同步在请求路径内（``smtplib``
timeout=30、Resend timeout=15）。下游（SMTP relay / Resend）抖动时每次请求都要等到
下游给出结论，客户端重试再放大请求量，线程池被打满后整段入口只能回 5xx。熔断让
「已知下游不可用」的短窗口内不再发起调用，直接快速失败；in-flight 上限阻止同时排队
的请求把线程池占死。

状态机（closed → open → half-open）：
- closed：失败计数累加，达到 ``failure_threshold`` 打开；
- open：``cooldown_seconds`` 内一律拒绝（``circuit_open``），到期后放行**一个**探测；
- half-open：探测成功关闭并清零计数，失败立即重开（重新计时）。

计数器只由「真实调用下游并失败」推进——限流判定在占用发送闸之前完成，provider 未配置
（RuntimeError）按中性结果结算，不把配置问题算成下游抖动。

进程内状态：四进程拓扑下各进程独立计数，与 ``routes/settings.py`` 的提交频率闸同口径。
"""
from __future__ import annotations

import threading
import time

#: 连续失败多少走「下游不可用」判定。三个发码入口共用同一计数，阈值取小值以便故障期
#: 尽早止损：一次抖动通常已连续失败多次。
FAILURE_THRESHOLD = 3
#: 打开后的冷却窗口（秒）。到期放行单个探测请求。
COOLDOWN_SECONDS = 30
#: 同时调用下游的上限；超出即快速失败，避免线程池被打满。
MAX_INFLIGHT = 8

#: ``acquire()`` 的拒绝原因（与 verification 的失败 reason 同词表）。
REASON_CIRCUIT_OPEN = "circuit_open"
REASON_INFLIGHT_SATURATED = "inflight_saturated"


def _now() -> float:
    """发送闸的时钟（单一取时点；测试用它注入固定时间）。"""
    return time.time()


class SendGuard:
    """进程内发送闸：熔断状态机 + in-flight 计数。"""

    def __init__(self, failure_threshold: int = FAILURE_THRESHOLD,
                 cooldown_seconds: int = COOLDOWN_SECONDS,
                 max_inflight: int = MAX_INFLIGHT) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._cooldown_seconds = max(0, int(cooldown_seconds))
        self._max_inflight = max(1, int(max_inflight))
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at = 0.0
        self._probing = False
        self._inflight = 0

    # -- 占用 / 结算 -----------------------------------------------------

    def acquire(self) -> str:
        """尝试占用一次下游调用。

        返回空串 = 放行（调用方必须在 ``finally`` 里 ``release()``）；
        返回拒绝原因（``circuit_open`` / ``inflight_saturated``）= 不得调用下游。
        """
        now = _now()
        with self._lock:
            if self._opened_at:
                if now - self._opened_at < self._cooldown_seconds:
                    return REASON_CIRCUIT_OPEN
                if self._probing:
                    # 冷却已过但探测请求仍在飞：其余请求继续快速失败
                    return REASON_CIRCUIT_OPEN
                self._probing = True
            if self._inflight >= self._max_inflight:
                if self._probing:
                    self._probing = False
                return REASON_INFLIGHT_SATURATED
            self._inflight += 1
            return ""

    def release(self, ok: bool | None) -> None:
        """结算一次占用。``ok`` 为 ``None`` 表示中性结果（不推进熔断状态机）。"""
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1
            in_half_open = self._probing
            self._probing = False
            if ok is None:
                # 中性：半开探测失败于调用之外（如 provider 未配置）→ 保持 open 等下一个周期
                return
            if ok:
                self._failures = 0
                self._opened_at = 0.0
                return
            if in_half_open or self._opened_at:
                self._opened_at = _now()
                return
            self._failures += 1
            if self._failures >= self._failure_threshold:
                self._opened_at = _now()
                self._failures = 0

    def reset(self) -> None:
        """清空全部状态（测试隔离；不在业务路径调用）。"""
        with self._lock:
            self._failures = 0
            self._opened_at = 0.0
            self._probing = False
            self._inflight = 0

    # -- 观测 -----------------------------------------------------------

    def snapshot(self) -> dict:
        """当前状态快照（日志/测试用）。"""
        with self._lock:
            return {
                "open": bool(self._opened_at),
                "opened_at": self._opened_at,
                "failures": self._failures,
                "probing": self._probing,
                "inflight": self._inflight,
            }


_guard = SendGuard()


def get_send_guard() -> SendGuard:
    """进程内单例。"""
    return _guard