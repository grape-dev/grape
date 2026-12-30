"""可观测观测循环单 leader 租约与 kill switch。

数值依据（五源登记：源码默认 + 环境变量覆盖 + 既有项目口径）：
- 告警评估循环 tick=30s、指标汇总循环 tick=60s（环境变量 GRAPE_OBS_ALERT_TICK_SEC /
  GRAPE_OBS_ROLLUP_TICK_SEC 可覆盖，默认与 main.py / server_tasks.py 原硬编码间隔一致）；
- 锁 TTL 默认 = 2 × tick（alert 60s、rollup 120s），保证单个 tick 执行窗口内租约不提前
  过期，并与 repo_pipeline 既有 loop_lease_ttl=max(180, tick×3) 的「TTL 覆盖多个周期」
  口径及 Issue #8615「保留可观测心跳、覆盖锁失效窗口」验收一致；
- 续期间隔 = ttl / 3（下限 1.0s），与 repo_pipeline refresh_with_lock 心跳同口径；
  单次续期失败即置失主并中止后续写入（TTL 内同 holder 可重新接管），避免失租写窗口；
- TTL/续期比例均可用环境变量覆盖：GRAPE_OBS_ALERT_LOCK_TTL、GRAPE_OBS_ROLLUP_LOCK_TTL、
  GRAPE_OBS_LEADER_RENEW_DIVISOR；
- 指标注册失败重试冷却 = rollup tick（默认 60s），与汇总周期同口径，环境变量
  GRAPE_OBS_LEADER_METRICS_RETRY_SEC 可覆盖，避免 prometheus_client/registry 缺失时每 tick
  重复导入与告警日志刷屏，故障恢复后在下一个冷却周期重新接入。
"""
import asyncio
import logging
import os
import time

from src.kernel.env_values import env_positive_float, env_positive_int

log = logging.getLogger(__name__)

OBS_ALERT_LOCK_KEY = "obs_alert_eval"
OBS_ROLLUP_LOCK_KEY = "obs_rollup_catch_up"
OBS_ALERT_TICK_SEC = env_positive_int("GRAPE_OBS_ALERT_TICK_SEC", 30)
OBS_ROLLUP_TICK_SEC = env_positive_int("GRAPE_OBS_ROLLUP_TICK_SEC", 60)
OBS_ALERT_LOCK_TTL = env_positive_int("GRAPE_OBS_ALERT_LOCK_TTL", OBS_ALERT_TICK_SEC * 2)
OBS_ROLLUP_LOCK_TTL = env_positive_int("GRAPE_OBS_ROLLUP_LOCK_TTL", OBS_ROLLUP_TICK_SEC * 2)
OBS_LEADER_RENEW_DIVISOR = env_positive_float("GRAPE_OBS_LEADER_RENEW_DIVISOR", 3.0)
OBS_LOOPS_ENABLED_ENV = "GRAPE_OBS_LOOPS_ENABLED"
OBS_ALERT_ENABLED_ENV = "GRAPE_OBS_ALERT_ENABLED"
OBS_ROLLUP_ENABLED_ENV = "GRAPE_OBS_ROLLUP_ENABLED"

OBS_LEADER_METRICS_RETRY_SEC = env_positive_float(
    "GRAPE_OBS_LEADER_METRICS_RETRY_SEC", float(OBS_ROLLUP_TICK_SEC))

_METRICS = None
_METRICS_RETRY_AT = None


class LeaseLostError(RuntimeError):
    pass


def _metrics():
    global _METRICS, _METRICS_RETRY_AT
    if _METRICS is not None:
        return _METRICS
    if _METRICS_RETRY_AT is not None and time.time() < _METRICS_RETRY_AT:
        return None
    try:
        from prometheus_client import Counter, Gauge
        from src.domains.insight.observability import registry
        _METRICS = {
            "is_leader": Gauge(
                "grape_obs_loop_leader_is_leader",
                "Whether this instance currently holds the observability loop lease",
                ["loop"], registry=registry),
            "lease_lost": Counter(
                "grape_obs_loop_leader_lease_lost_total",
                "Observability loop leader lease lost events",
                ["loop"], registry=registry),
            "renew_failures": Counter(
                "grape_obs_loop_leader_renew_failures_total",
                "Observability loop leader lease renew failures",
                ["loop"], registry=registry),
            "kill_switch": Gauge(
                "grape_obs_loop_leader_kill_switch",
                "Observability loop kill switch state (1=enabled, 0=disabled)",
                ["loop"], registry=registry),
            "state_since": Gauge(
                "grape_obs_loop_leader_state_since_unixtime",
                "Observability loop leader state last transition unix timestamp (no-leader duration = now - value)",
                ["loop"], registry=registry),
            "ticks": Counter(
                "grape_obs_loop_leader_ticks_total",
                "Observability loop leader ticks executed",
                ["loop"], registry=registry),
        }
    except Exception as e:
        log.warning(f"obs loop leader metrics wiring failed: {e}")
        _METRICS = None
        _METRICS_RETRY_AT = time.time() + OBS_LEADER_METRICS_RETRY_SEC
    return _METRICS


def _metric(name: str, loop: str, op: str, value: float = 1) -> None:
    p = _metrics()
    if not p:
        return
    try:
        m = p[name].labels(loop=loop)
        if op == "inc":
            m.inc()
        elif op == "set":
            m.set(value)
    except Exception as e:
        log.warning(f"obs loop leader metric update failed: name={name} loop={loop} {e}")


def _env_enabled(name: str) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off")


def obs_loops_enabled() -> bool:
    return _env_enabled(OBS_LOOPS_ENABLED_ENV)


def obs_alert_enabled() -> bool:
    return obs_loops_enabled() and _env_enabled(OBS_ALERT_ENABLED_ENV)


def obs_rollup_enabled() -> bool:
    return obs_loops_enabled() and _env_enabled(OBS_ROLLUP_ENABLED_ENV)


def set_kill_switch(loop: str, enabled: bool) -> None:
    _metric("kill_switch", loop, "set", 1 if enabled else 0)


def record_tick(loop: str) -> None:
    _metric("ticks", loop, "inc")


def _renew_interval(ttl: int) -> float:
    return max(1.0, ttl / OBS_LEADER_RENEW_DIVISOR)


class LeaderLease:
    def __init__(self, loop: str, lock_key: str, ttl: int):
        self.loop = loop
        self.lock_key = lock_key
        self.ttl = max(1, int(ttl))
        self._leader = False
        self._ever_leader = False
        self._renew_task = None
        self._closed = False
        self._state_lock = asyncio.Lock()

    @property
    def is_leader(self) -> bool:
        return self._leader

    def _set_leader(self, value: bool) -> None:
        if value:
            self._ever_leader = True
        self._leader = value
        _metric("is_leader", self.loop, "set", 1 if value else 0)
        _metric("state_since", self.loop, "set", time.time())

    async def _renew_once(self, count_failure: bool = True) -> bool:
        from src.kernel.lock import renew_lock
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("obs.loop_leader.renew", {"loop": self.loop}), \
                feature_profile({"feature": f"obs_{self.loop}", "operation": "leader_renew"}):
            try:
                ok = bool(await asyncio.to_thread(renew_lock, self.lock_key, self.ttl))
            except Exception as e:
                log.warning(f"obs leader renew error: loop={self.loop} key={self.lock_key} {e}")
                ok = False
            if not ok and count_failure:
                _metric("renew_failures", self.loop, "inc")
            return ok

    async def acquire_or_renew(self) -> bool:
        from src.kernel.lock import acquire_lock
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        async with self._state_lock:
            if self._closed:
                return False
            if self._leader:
                return True
            with feature_span("obs.loop_leader.acquire", {"loop": self.loop}), \
                    feature_profile({"feature": f"obs_{self.loop}", "operation": "leader_acquire"}):
                reclaimed = await self._renew_once(count_failure=False)
                if reclaimed:
                    self._set_leader(True)
                    log.info(f"obs leader reclaimed: loop={self.loop} key={self.lock_key} ttl={self.ttl}")
                    return True
                try:
                    acquired = bool(await asyncio.to_thread(acquire_lock, self.lock_key, self.ttl))
                except Exception as e:
                    log.warning(f"obs leader acquire error: loop={self.loop} key={self.lock_key} {e}")
                    acquired = False
                if acquired:
                    self._set_leader(True)
                    log.info(f"obs leader acquired: loop={self.loop} key={self.lock_key} ttl={self.ttl}")
            return self._leader

    async def _renew_loop(self) -> None:
        interval = _renew_interval(self.ttl)
        while not self._closed:
            await asyncio.sleep(interval)
            if self._closed:
                break
            async with self._state_lock:
                if self._closed or not self._leader:
                    continue
                ok = await self._renew_once()
                if not ok:
                    self._set_leader(False)
                    _metric("lease_lost", self.loop, "inc")
                    log.warning(f"obs leader lease lost: loop={self.loop} key={self.lock_key}")

    def start_renewer(self) -> None:
        if self._renew_task is None and not self._closed:
            self._renew_task = asyncio.create_task(self._renew_loop())

    async def close(self) -> None:
        self._closed = True
        if self._renew_task is not None:
            self._renew_task.cancel()
            try:
                await self._renew_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.warning(f"obs leader renewer task failed on close: loop={self.loop} {e}")
            self._renew_task = None
        if self._leader:
            self._set_leader(False)
        if self._ever_leader:
            from src.kernel.lock import release_lock
            try:
                await asyncio.to_thread(release_lock, self.lock_key)
            except Exception as e:
                log.warning(f"obs leader release failed: loop={self.loop} key={self.lock_key} {e}")