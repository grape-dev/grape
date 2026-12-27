
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone

from src.kernel.config import log

MINUTE_WINDOW_S = 60
HOUR_WINDOW_S = 3600


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"{name} 非法值 '{raw}'（非整数），回退默认 {default}")
        return default
    if val < lo or val > hi:
        log.warning(f"{name} 非法值 '{raw}'（超出 {lo}~{hi} 范围），回退默认 {default}")
        return default
    return val


def _minute_limit() -> int:
    return _env_int("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", 10, 1, 100000)


def _hour_limit() -> int:
    return _env_int("RUNTIME_AUTH_FAIL_HOUR_LIMIT", 60, 1, 1000000)


def _ban_seconds() -> int:
    return _env_int("RUNTIME_AUTH_BAN_SECONDS", 600, 1, 86400)


def _max_ips() -> int:
    return _env_int("RUNTIME_AUTH_FAIL_MAX_IPS", 10000, 100, 1000000)


def _iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return str(ts)


class _IpFailState:

    __slots__ = ("minute", "hour", "banned_until", "win", "logged_in_win",
                 "agg_count", "agg_first", "agg_last", "agg_prefixes", "agg_endpoints")

    def __init__(self, now: float):
        self.minute: deque = deque()
        self.hour: deque = deque()
        self.banned_until = 0.0
        self.win = int(now // MINUTE_WINDOW_S)
        self.logged_in_win = False
        self.agg_count = 0
        self.agg_first = 0.0
        self.agg_last = 0.0
        self.agg_prefixes: set = set()
        self.agg_endpoints: set = set()

    def prune(self, now: float) -> None:
        while self.minute and self.minute[0] <= now - MINUTE_WINDOW_S:
            self.minute.popleft()
        while self.hour and self.hour[0] <= now - HOUR_WINDOW_S:
            self.hour.popleft()

    def stale(self, now: float) -> bool:
        return (not self.minute and not self.hour
                and (not self.banned_until or now >= self.banned_until))


class FailureOutcome:

    __slots__ = ("action", "retry_after", "log_line")

    def __init__(self, action: str, retry_after: int = 0, log_line: str = ""):
        self.action = action
        self.retry_after = retry_after
        self.log_line = log_line


class AuthFailureBudget:

    def __init__(self):
        self._lock = threading.Lock()
        self._states: dict = {}
        self._unknown_state = None

    def check_banned(self, ip: str, now: float = None) -> int:
        if not ip:
            return 0
        now = time.time() if now is None else now
        with self._lock:
            st = self._states.get(ip)
            if not st or not st.banned_until or now >= st.banned_until:
                return 0
            return int(st.banned_until - now) + 1

    def record_failure(self, ip: str, prefix: str, endpoint: str,
                       now: float = None, peer: str = "") -> FailureOutcome:
        now = time.time() if now is None else now
        if not ip:
            return self._record_unknown_failure(prefix, endpoint, now, peer=peer)
        with self._lock:
            st = self._states.get(ip)
            if st and st.banned_until and now < st.banned_until:
                return FailureOutcome("ban", int(st.banned_until - now) + 1)
            if st is None:
                self._evict_if_full(now)
                st = _IpFailState(now)
                self._states[ip] = st
            st.prune(now)
            st.minute.append(now)
            st.hour.append(now)
            minute_n = len(st.minute)
            hour_n = len(st.hour)

            if hour_n > _hour_limit():
                ban_s = _ban_seconds()
                st.banned_until = now + ban_s
                action, retry_after = "ban", ban_s
            elif minute_n > _minute_limit():
                k = minute_n - _minute_limit()
                drop_at = st.minute[k - 1] + MINUTE_WINDOW_S
                action, retry_after = "throttle", max(1, int(drop_at - now) + 1)
            else:
                action, retry_after = "reject", 0

            log_line = self._aggregate_summary(
                st, ip, prefix, endpoint, now, action, minute_n, hour_n, peer=peer)
            return FailureOutcome(action, retry_after, log_line)

    def _record_unknown_failure(self, prefix: str, endpoint: str, now: float,
                                peer: str = "") -> "FailureOutcome":
        with self._lock:
            if self._unknown_state is None:
                self._unknown_state = _IpFailState(now)
            log_line = self._aggregate_summary(
                self._unknown_state, "unknown", prefix, endpoint, now, "reject", 0, 0,
                peer=peer)
            return FailureOutcome("reject", 0, log_line)

    def _aggregate_summary(self, st: "_IpFailState", ip: str, prefix: str,
                           endpoint: str, now: float, action: str,
                           minute_n: int, hour_n: int, peer: str = "") -> str:
        win = int(now // MINUTE_WINDOW_S)
        if st.win != win:
            st.win = win
            st.logged_in_win = False
        st.agg_count += 1
        st.agg_first = st.agg_first or now
        st.agg_last = now
        st.agg_prefixes.add(str(prefix)[:24])
        st.agg_endpoints.add(str(endpoint)[:80])

        if not (action == "ban" or not st.logged_in_win):
            return ""
        st.logged_in_win = True
        log_line = (
            f"runtime credential rejected: ip={ip} ban_key={ip} peer={peer or ip}"
            f" window_count={st.agg_count}"
            f" first={_iso(st.agg_first)} last={_iso(st.agg_last)}"
            f" prefixes={','.join(sorted(st.agg_prefixes))}"
            f" endpoints={','.join(sorted(st.agg_endpoints))}"
            f" minute={minute_n} hour={hour_n} action={action}")
        st.agg_count = 0
        st.agg_first = 0.0
        st.agg_last = 0.0
        st.agg_prefixes = set()
        st.agg_endpoints = set()
        return log_line

    def _evict_if_full(self, now: float) -> None:
        cap = _max_ips()
        if len(self._states) < cap:
            return
        for _ip in [k for k, v in self._states.items() if v.stale(now)]:
            del self._states[_ip]
        if len(self._states) < cap:
            return

        def _last_seen(st: "_IpFailState") -> float:
            if st.minute:
                return st.minute[-1]
            if st.hour:
                return st.hour[-1]
            return st.banned_until

        need = len(self._states) - cap + 1
        evictable = sorted(
            (ip for ip, st in self._states.items()
             if not (st.banned_until and now < st.banned_until)),
            key=lambda ip: _last_seen(self._states[ip]))
        for _ip in evictable[:need]:
            del self._states[_ip]
        dropped = min(need, len(evictable))
        if len(self._states) < cap:
            if dropped:
                log.warning(
                    f"auth failure budget: tracked ips reached cap, evicted {dropped} least-recent entries")
            return

        need = len(self._states) - cap + 1
        by_expiry = sorted(self._states, key=lambda ip: self._states[ip].banned_until)
        for _ip in by_expiry[:need]:
            del self._states[_ip]
        log.warning(
            f"auth failure budget: tracked ips reached cap with only active bans, evicted {need} earliest bans")

    def reset(self) -> None:
        with self._lock:
            self._states.clear()
            self._unknown_state = None


auth_failure_gate = AuthFailureBudget()
