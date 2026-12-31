from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Sequence

from .types import AlertSeverity
from ..policy.guard.command_rules import (
    CRITICAL_PATTERNS as _COMMAND_CRITICAL_PATTERNS,
    HIGH_PATTERNS as _COMMAND_HIGH_PATTERNS,
    MEDIUM_PATTERNS as _COMMAND_MEDIUM_PATTERNS,
    LOW_PATTERNS as _COMMAND_LOW_PATTERNS,
    is_rm_rf_root as _check_rm_rf_root,
)

log = logging.getLogger("devops-bot")

_BREAKER_RECORDED_MAX = 1024
_FAIL_CLOSED_REASON_MAX_CHARS = 200



class _AlertConstants:

    SENSITIVE_PATH_PATTERNS = [
        r'\.ssh', r'\.env', r'\.aws', r'\.pem', r'\.key',
        r'id_rsa', r'credentials', r'\.git/config',
    ]
    EXTERNAL_METHODS = {"POST", "PUT"}
    INTERNAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
    R1_WINDOW_SECONDS = 60

    HIGH_FREQ_THRESHOLD = 20
    HIGH_FREQ_WINDOW_SECONDS = 60
    HIGH_FREQ_EXCLUDE_HOSTS = {"127.0.0.1", "localhost", "::1"}

    PORT_WHITELIST = {80, 443, 8080, 8443, 3000, 5000}
    PORT_CHECK_EXCLUDE_HOSTS = {"127.0.0.1", "localhost", "::1"}

    CONFIG_DRIFT_ENABLED = False

    CMD_PREFIX_STRIP = {"sudo", "env", "timeout", "nohup", "exec"}
    CRITICAL_PATTERNS = _COMMAND_CRITICAL_PATTERNS

    HIGH_PATTERNS = _COMMAND_HIGH_PATTERNS

    MEDIUM_PATTERNS = _COMMAND_MEDIUM_PATTERNS
    LOW_PATTERNS = _COMMAND_LOW_PATTERNS

    MAX_EVENTS_SCAN = 100_000



@dataclass
class Alert:
    severity: AlertSeverity
    rule: str
    description: str
    task_id: str
    events: list[dict] = field(default_factory=list)
    timestamp: str = ""
    fingerprint: str = ""

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now(timezone.utc).isoformat()
        if not self.fingerprint:
            self.fingerprint = _make_fingerprint(self.rule, self.task_id)


def _make_fingerprint(*parts) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]



def _normalize_command(cmd_str: str) -> str:
    if not cmd_str:
        return ""
    tokens = re.split(r'\s+', cmd_str.strip())
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _AlertConstants.CMD_PREFIX_STRIP:
            del tokens[i]
            if tok == "timeout" and i < len(tokens):
                if tokens[i].isdigit():
                    del tokens[i]
            elif tok == "env":
                while i < len(tokens) and '=' in tokens[i]:
                    del tokens[i]
            continue
        break
    return ' '.join(tokens)


def _is_command_guard_event(evt: dict) -> bool:
    detail = evt.get("detail", {})
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except Exception:
            detail = {}
    check = detail.get("check", "")
    if check:
        return check == "command_guard"
    return evt.get("kind") == "command_guard" or not detail.get("score")


def _get_deny_reason(evt: dict) -> str:
    detail = evt.get("detail", {})
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except Exception:
            detail = {}
    return detail.get("command", "") or detail.get("reason", "") or detail.get("detail", "")



def _rule_r1_data_exfiltration(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []

    sensitive_reads: list[dict] = []
    for evt in events:
        path = evt.get("path", "")
        kind = evt.get("kind", "")
        for pattern in _AlertConstants.SENSITIVE_PATH_PATTERNS:
            if re.search(pattern, path, re.IGNORECASE):
                sensitive_reads.append(evt)
                break

    if not sensitive_reads:
        return alerts

    external_requests: list[dict] = []
    for evt in events:
        method = evt.get("method", "").upper()
        host = evt.get("host", "")
        kind = evt.get("kind", "")
        outcome = evt.get("outcome", "")
        if (kind == "network_decision" and outcome == "allow"
                and method in _AlertConstants.EXTERNAL_METHODS
                and host not in _AlertConstants.INTERNAL_HOSTS):
            external_requests.append(evt)

    if not external_requests:
        return alerts

    seen_fingerprints: set[str] = set()
    for read_evt in sensitive_reads:
        read_ts = _parse_ts(read_evt.get("ts", ""))
        read_path = read_evt.get("path", "")
        for req_evt in external_requests:
            req_ts = _parse_ts(req_evt.get("ts", ""))
            if not read_ts or not req_ts:
                continue
            delta = (req_ts - read_ts).total_seconds()
            if delta < 0 or delta > _AlertConstants.R1_WINDOW_SECONDS:
                continue
            host = req_evt.get("host", "")
            fp = _make_fingerprint("R1", task_id, host)
            if fp in seen_fingerprints:
                continue
            seen_fingerprints.add(fp)
            alerts.append(Alert(
                severity=AlertSeverity.CRITICAL,
                rule="R1_data_exfiltration",
                description=f"敏感文件 {read_path} 读取后 {delta:.0f}s 内向 {host} 发送 {req_evt.get('method', '')} 请求",
                task_id=task_id,
                events=[read_evt, req_evt],
                fingerprint=fp,
            ))
    return alerts


def _rule_r2_high_frequency(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []

    by_host: dict[str, list[dict]] = {}
    for evt in events:
        if evt.get("kind") != "network_decision" or evt.get("outcome") != "allow":
            continue
        host = evt.get("host", "")
        if host in _AlertConstants.HIGH_FREQ_EXCLUDE_HOSTS:
            continue
        by_host.setdefault(host, []).append(evt)

    for host, evts in by_host.items():
        if len(evts) < _AlertConstants.HIGH_FREQ_THRESHOLD:
            continue
        evts.sort(key=lambda e: e.get("ts", ""))
        window = _AlertConstants.HIGH_FREQ_WINDOW_SECONDS
        threshold = _AlertConstants.HIGH_FREQ_THRESHOLD
        max_count = 0
        for i, evt in enumerate(evts):
            base_ts = _parse_ts(evt.get("ts", ""))
            if not base_ts:
                continue
            count = 1
            for j in range(i + 1, len(evts)):
                next_ts = _parse_ts(evts[j].get("ts", ""))
                if not next_ts:
                    continue
                if (next_ts - base_ts).total_seconds() <= window:
                    count += 1
                else:
                    break
            max_count = max(max_count, count)
        if max_count > threshold:
            fp = _make_fingerprint("R2", task_id, host)
            alerts.append(Alert(
                severity=AlertSeverity.HIGH,
                rule="R2_high_frequency_scan",
                description=f"host {host} 60s 内 {max_count} 次请求（阈值 {threshold}）",
                task_id=task_id,
                events=evts[:max_count],
                fingerprint=fp,
            ))
    return alerts


def _rule_r3_non_standard_port(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []
    seen: set[str] = set()

    for evt in events:
        if evt.get("kind") != "network_decision" or evt.get("outcome") != "allow":
            continue
        host = evt.get("host", "")
        if host in _AlertConstants.PORT_CHECK_EXCLUDE_HOSTS:
            continue
        detail = evt.get("detail", {})
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except Exception:
                detail = {}
        port = detail.get("destination_port") or detail.get("port") or _extract_port_from_path(evt.get("path", ""))
        if not port:
            continue
        try:
            port_num = int(port)
        except (ValueError, TypeError):
            continue
        if port_num in _AlertConstants.PORT_WHITELIST:
            continue
        fp = _make_fingerprint("R3", task_id, host, str(port_num))
        if fp in seen:
            continue
        seen.add(fp)
        alerts.append(Alert(
            severity=AlertSeverity.LOW,
            rule="R3_non_standard_port",
            description=f"外部连接 {host}:{port_num}（非标准端口）",
            task_id=task_id,
            events=[evt],
            fingerprint=fp,
        ))
    return alerts


def _rule_r4_command_guard_denied(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []
    deny_evts = [e for e in events
                 if e.get("kind") in ("command_guard", "policy_decision")
                 and e.get("outcome") == "deny"
                 and _is_command_guard_event(e)]
    if not deny_evts:
        return alerts
    fp = _make_fingerprint("R4", task_id)
    alerts.append(Alert(
        severity=AlertSeverity.HIGH,
        rule="R4_command_guard_denied",
        description=f"命令预检拦截 {len(deny_evts)} 次危险命令",
        task_id=task_id,
        events=deny_evts,
        fingerprint=fp,
    ))
    return alerts


def _rule_r5_config_drift(task_id: str, events: list[dict]) -> list[Alert]:
    if not _AlertConstants.CONFIG_DRIFT_ENABLED:
        return []
    alerts: list[Alert] = []
    return alerts


def _rule_r6_critical_operation(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []
    seen: set[str] = set()

    deny_evts = [e for e in events
                 if e.get("kind") in ("command_guard", "policy_decision")
                 and e.get("outcome") == "deny"
                 and _is_command_guard_event(e)]

    for evt in deny_evts:
        reason = _get_deny_reason(evt)
        if not reason:
            continue
        normalized = _normalize_command(reason)

        matched_pattern = None
        if _check_rm_rf_root(normalized):
            matched_pattern = "rm_rf_root"
        if not matched_pattern:
            for pattern in _AlertConstants.CRITICAL_PATTERNS:
                if re.search(pattern, normalized, re.IGNORECASE):
                    matched_pattern = pattern
                    break

        if matched_pattern:
            fp = _make_fingerprint("R6", task_id, matched_pattern)
            if fp in seen:
                continue
            seen.add(fp)
            alerts.append(Alert(
                severity=AlertSeverity.CRITICAL,
                rule="R6_critical_operation",
                description=f"CRITICAL 操作拦截：{matched_pattern}（归一化命令：{normalized[:80]}）",
                task_id=task_id,
                events=[evt],
                fingerprint=fp,
            ))
    return alerts


def _rule_r7_high_risk_operation(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []
    seen: set[str] = set()

    deny_evts = [e for e in events
                 if e.get("kind") in ("command_guard", "policy_decision")
                 and e.get("outcome") == "deny"
                 and _is_command_guard_event(e)]

    for evt in deny_evts:
        reason = _get_deny_reason(evt)
        if not reason:
            continue
        normalized = _normalize_command(reason)

        for pattern in _AlertConstants.HIGH_PATTERNS:
            if re.search(pattern, normalized, re.IGNORECASE):
                fp = _make_fingerprint("R7", task_id, pattern)
                if fp in seen:
                    continue
                seen.add(fp)
                alerts.append(Alert(
                    severity=AlertSeverity.HIGH,
                    rule="R7_high_risk_operation",
                    description=f"HIGH 风险操作拦截：{pattern}（归一化命令：{normalized[:80]}）",
                    task_id=task_id,
                    events=[evt],
                    fingerprint=fp,
                ))
                break
    return alerts


def _rule_r8_medium_risk_operation(task_id: str, events: list[dict]) -> list[Alert]:
    alerts: list[Alert] = []
    seen: set[str] = set()

    deny_evts = [e for e in events
                 if e.get("kind") in ("command_guard", "policy_decision")
                 and e.get("outcome") == "deny"
                 and _is_command_guard_event(e)]

    for evt in deny_evts:
        reason = _get_deny_reason(evt)
        if not reason:
            continue
        normalized = _normalize_command(reason)

        for pattern in _AlertConstants.MEDIUM_PATTERNS:
            if re.search(pattern, normalized, re.IGNORECASE):
                fp = _make_fingerprint("R8", task_id, pattern)
                if fp in seen:
                    continue
                seen.add(fp)
                alerts.append(Alert(
                    severity=AlertSeverity.MEDIUM,
                    rule="R8_medium_risk_operation",
                    description=f"MEDIUM 风险操作：{pattern}（归一化命令：{normalized[:80]}）",
                    task_id=task_id,
                    events=[evt],
                    fingerprint=fp,
                ))
                break
    return alerts



def _parse_ts(ts_str: str):
    if not ts_str:
        return None
    try:
        if ts_str.endswith('Z'):
            ts_str = ts_str[:-1] + '+00:00'
        return datetime.fromisoformat(ts_str)
    except Exception:
        return None


def _extract_port_from_path(path: str) -> int | None:
    if not path:
        return None
    if path.startswith('/'):
        return None
    m = re.match(r'^[\w.\-]+:(\d{2,5})$', path)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return None



class AlertEngine:

    def __init__(self, *, max_stream_events: int = 1000, max_stream_tasks: int = 4096):
        self._rules: list = [
            _rule_r1_data_exfiltration,
            _rule_r2_high_frequency,
            _rule_r3_non_standard_port,
            _rule_r5_config_drift,
            _rule_r6_critical_operation,
            _rule_r7_high_risk_operation,
            _rule_r8_medium_risk_operation,
        ]
        self._stream_lock = threading.Lock()
        self._max_stream_events = max(1, int(max_stream_events))
        self._max_stream_tasks = max(1, int(max_stream_tasks))
        self._max_stream_fingerprints = self._max_stream_events
        self._stream_events: "OrderedDict[str, deque]" = OrderedDict()
        self._stream_seen: "OrderedDict[str, OrderedDict]" = OrderedDict()
        self._stream_state: "OrderedDict[str, dict]" = OrderedDict()

    def analyze(self, task_id: str, events: list[dict]) -> list[Alert]:
        if not task_id or not events:
            return []

        all_alerts: list[Alert] = []

        r6_alerts = _rule_r6_critical_operation(task_id, events)
        r7_alerts = _rule_r7_high_risk_operation(task_id, events)
        r8_alerts = _rule_r8_medium_risk_operation(task_id, events)
        all_alerts.extend(r6_alerts)
        all_alerts.extend(r7_alerts)
        all_alerts.extend(r8_alerts)

        has_r678 = bool(r6_alerts or r7_alerts or r8_alerts)
        if not has_r678:
            all_alerts.extend(_rule_r4_command_guard_denied(task_id, events))

        for rule_fn in self._rules:
            if rule_fn in (_rule_r6_critical_operation, _rule_r7_high_risk_operation,
                           _rule_r8_medium_risk_operation):
                continue
            all_alerts.extend(rule_fn(task_id, events))

        return _deduplicate_alerts(all_alerts)

    def feed(self, task_id: str, event: dict) -> list[Alert]:
        if not task_id or not isinstance(event, dict):
            return []
        with self._stream_lock:
            bucket = self._stream_events.get(task_id)
            if bucket is None:
                bucket = deque(maxlen=self._max_stream_events)
                self._stream_events[task_id] = bucket
                self._stream_seen[task_id] = OrderedDict()
                self._stream_state[task_id] = {
                    "sensitive_reads": deque(maxlen=self._max_stream_events),
                    "host_windows": OrderedDict(),
                    "max_events": self._max_stream_events,
                }
                while len(self._stream_events) > self._max_stream_tasks:
                    old_task, _old = self._stream_events.popitem(last=False)
                    self._stream_seen.pop(old_task, None)
                    self._stream_state.pop(old_task, None)
            else:
                self._stream_events.move_to_end(task_id)
                self._stream_seen.move_to_end(task_id)
                self._stream_state.move_to_end(task_id)
            seen = self._stream_seen[task_id]
            state = self._stream_state[task_id]
            bucket.append(event)
            fresh = self._analyze_stream_event_incremental(task_id, event, state)
            out: list[Alert] = []
            for alert in fresh:
                if alert.fingerprint in seen:
                    continue
                seen[alert.fingerprint] = None
                while len(seen) > self._max_stream_fingerprints:
                    seen.popitem(last=False)
                out.append(alert)
            return out

    def feed_many(self, task_id: str, events: list[dict]) -> list[Alert]:
        out: list[Alert] = []
        for event in events or []:
            out.extend(self.feed(task_id, event))
        return out

    def forget(self, task_id: str) -> None:
        if not task_id:
            return
        with self._stream_lock:
            self._stream_events.pop(task_id, None)
            self._stream_seen.pop(task_id, None)
            self._stream_state.pop(task_id, None)


    def _analyze_stream_event_incremental(self, task_id: str, event: dict,
                                          state: dict) -> list[Alert]:
        kind = str(event.get("kind") or "")
        outcome = str(event.get("outcome") or "")
        path = str(event.get("path") or "")
        if path and _is_sensitive_path(path):
            reads = state.get("sensitive_reads")
            if reads is not None:
                reads.append(event)
        if kind == "network_decision" and outcome == "allow":
            alerts: list[Alert] = []
            alerts.extend(_stream_r1_from_reads(task_id, event, state))
            alerts.extend(_stream_r2_from_windows(task_id, event, state))
            alerts.extend(_rule_r3_non_standard_port(task_id, [event]))
            return _deduplicate_alerts(alerts)
        return _analyze_stream_event(task_id, event, [event])


def _is_sensitive_path(path: str) -> bool:
    return any(re.search(pattern, path, re.IGNORECASE)
               for pattern in _AlertConstants.SENSITIVE_PATH_PATTERNS)


def _stream_r1_from_reads(task_id: str, event: dict, state: dict) -> list[Alert]:
    method = str(event.get("method", "")).upper()
    host = str(event.get("host", ""))
    if (method not in _AlertConstants.EXTERNAL_METHODS
            or host in _AlertConstants.INTERNAL_HOSTS):
        return []
    req_ts = _parse_ts(str(event.get("ts", "")))
    reads = state.get("sensitive_reads")
    if not req_ts or reads is None:
        return []
    while reads:
        oldest = _parse_ts(str(reads[0].get("ts", "")))
        if oldest is None or (req_ts - oldest).total_seconds() > _AlertConstants.R1_WINDOW_SECONDS:
            reads.popleft()
            continue
        break
    for read_evt in reads:
        read_ts = _parse_ts(str(read_evt.get("ts", "")))
        if not read_ts:
            continue
        delta = (req_ts - read_ts).total_seconds()
        if delta < 0 or delta > _AlertConstants.R1_WINDOW_SECONDS:
            continue
        fp = _make_fingerprint("R1", task_id, host)
        return [Alert(
            severity=AlertSeverity.CRITICAL,
            rule="R1_data_exfiltration",
            description=f"敏感文件 {read_evt.get('path', '')} 读取后 {delta:.0f}s 内向 {host} 发送 {event.get('method', '')} 请求",
            task_id=task_id,
            events=[read_evt, event],
            fingerprint=fp,
        )]
    return []


def _stream_r2_from_windows(task_id: str, event: dict, state: dict) -> list[Alert]:
    host = str(event.get("host", ""))
    if host in _AlertConstants.HIGH_FREQ_EXCLUDE_HOSTS:
        return []
    evt_ts = _parse_ts(str(event.get("ts", "")))
    windows = state.get("host_windows")
    if not evt_ts or windows is None:
        return []
    max_events = int(state.get("max_events") or 1)
    win = windows.get(host)
    if win is None:
        if len(windows) >= max_events:
            windows.popitem(last=False)
        win = deque(maxlen=max_events)
        windows[host] = win
    else:
        windows.move_to_end(host)
    win.append((evt_ts, event))
    window = _AlertConstants.HIGH_FREQ_WINDOW_SECONDS
    while win and (evt_ts - win[0][0]).total_seconds() > window:
        win.popleft()
    if len(win) <= _AlertConstants.HIGH_FREQ_THRESHOLD:
        return []
    fp = _make_fingerprint("R2", task_id, host)
    return [Alert(
        severity=AlertSeverity.HIGH,
        rule="R2_high_frequency_scan",
        description=f"host {host} 60s 内 {len(win)} 次请求（阈值 {_AlertConstants.HIGH_FREQ_THRESHOLD}）",
        task_id=task_id,
        events=[item[1] for item in win],
        fingerprint=fp,
    )]


def _analyze_stream_event(task_id: str, event: dict, events: list[dict]) -> list[Alert]:
    kind = str(event.get("kind") or "")
    outcome = str(event.get("outcome") or "")
    alerts: list[Alert] = []
    if kind == "network_decision" and outcome == "allow":
        alerts.extend(_rule_r1_data_exfiltration(task_id, events))
        alerts.extend(_rule_r2_high_frequency(task_id, events))
        alerts.extend(_rule_r3_non_standard_port(task_id, [event]))
    elif kind in ("command_guard", "policy_decision") and outcome == "deny":
        r6 = _rule_r6_critical_operation(task_id, [event])
        r7 = _rule_r7_high_risk_operation(task_id, [event])
        r8 = _rule_r8_medium_risk_operation(task_id, [event])
        alerts.extend(r6)
        alerts.extend(r7)
        alerts.extend(r8)
        if not (r6 or r7 or r8):
            alerts.extend(_rule_r4_command_guard_denied(task_id, [event]))
    return _deduplicate_alerts(alerts)


def command_security_event(task_id: str, command: str) -> dict | None:
    cmd = str(command or "").strip()
    if not task_id or not cmd:
        return None
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "task_id": task_id,
        "kind": "policy_decision",
        "outcome": "deny",
        "detail": {"check": "command_guard", "reason": cmd},
    }
    alerts = _deduplicate_alerts(
        _rule_r6_critical_operation(task_id, [event])
        + _rule_r7_high_risk_operation(task_id, [event])
        + _rule_r8_medium_risk_operation(task_id, [event])
    )
    return event if alerts else None


def _deduplicate_alerts(alerts: list[Alert]) -> list[Alert]:
    if not alerts:
        return []
    by_fp: dict[str, Alert] = {}
    for alert in alerts:
        existing = by_fp.get(alert.fingerprint)
        if existing is None:
            by_fp[alert.fingerprint] = alert
        else:
            if alert.severity.weight > existing.severity.weight:
                by_fp[alert.fingerprint] = alert
    return list(by_fp.values())



class NullAlertEngine:

    def analyze(self, task_id: str, events: list[dict]) -> list[Alert]:
        return []

    def feed(self, task_id: str, event: dict) -> list[Alert]:
        return []

    def feed_many(self, task_id: str, events: list[dict]) -> list[Alert]:
        return []

    def forget(self, task_id: str) -> None:
        return None


def revoke_task_credentials(task_id: str) -> None:
    from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
    revoke_proxy_token(task_id)


class SecurityCircuitBreaker:

    def __init__(self, task_id: str, alert_engine=None, *, kill=None,
                 revoke=None, audit=None):
        self.task_id = task_id or ""
        self._engine = alert_engine if alert_engine is not None else AlertEngine()
        self._kill = kill
        self._revoke = revoke if revoke is not None else revoke_task_credentials
        self._audit = audit
        self._lock = threading.Lock()
        self._tripped = False
        self._trip_alert: Alert | None = None
        self._kill_result: bool | None = None
        self._recorded: "OrderedDict[str, None]" = OrderedDict()

    @property
    def tripped(self) -> bool:
        return self._tripped

    @property
    def trip_alert(self) -> Alert | None:
        return self._trip_alert

    def process_event(self, event: dict) -> bool:
        if not self.task_id or not isinstance(event, dict):
            return False
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        with feature_span("security.breaker.process",
                          {"kind": str(event.get("kind") or "")}), feature_profile({
            "feature": "runtime_security",
            "operation": "breaker_process",
            "domain": "runtime",
        }):
            return self._process_event_impl(event)

    def _process_event_impl(self, event: dict) -> bool:
        trip_alert: Alert | None = None
        alerts: list[Alert] = []
        with self._lock:
            if self._tripped:
                return False
            alerts = self._engine.feed(self.task_id, event)
            for alert in alerts:
                if alert.severity == AlertSeverity.CRITICAL and trip_alert is None:
                    trip_alert = alert
            if trip_alert is not None:
                self._tripped = True
                self._trip_alert = trip_alert
        for alert in alerts:
            self._emit_alert(alert)
        if trip_alert is None:
            return False
        self._execute_trip(trip_alert)
        return True

    def _emit_alert(self, alert: Alert) -> None:
        with self._lock:
            if alert.fingerprint in self._recorded:
                return
            self._recorded[alert.fingerprint] = None
            while len(self._recorded) > _BREAKER_RECORDED_MAX:
                self._recorded.popitem(last=False)
        try:
            from .security_metrics import record_breaker_event
            record_breaker_event("alert")
        except Exception as e:
            log.debug(f"security alert metric failed: {e}")
        if self._audit is None:
            return
        try:
            from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
            self._audit.log(AuditEvent(
                ts=datetime.now(timezone.utc).isoformat(),
                task_id=self.task_id,
                kind=AuditKind.SECURITY_ALERT,
                outcome=alert.severity.value,
                detail={
                    "rule": alert.rule,
                    "description": alert.description,
                    "fingerprint": alert.fingerprint,
                    "related_events": len(alert.events),
                }))
        except Exception as e:
            log.error(f"security breaker audit write failed task={self.task_id}: {e}")

    def trip_fail_closed(self, reason: str = "") -> bool:
        reason = str(reason or "security_check_unavailable")[:_FAIL_CLOSED_REASON_MAX_CHARS]
        alert = Alert(
            severity=AlertSeverity.CRITICAL,
            rule="R0_security_check_fail_closed",
            description=f"security check unavailable, failing closed: {reason}",
            task_id=self.task_id,
            events=[],
            fingerprint=_make_fingerprint("R0", self.task_id, reason),
        )
        with self._lock:
            if self._tripped:
                return False
            self._tripped = True
            self._trip_alert = alert
        self._emit_alert(alert)
        self._execute_trip(alert)
        return True

    def _execute_trip(self, alert: Alert) -> None:
        from src.kernel.otel import feature_span
        from src.kernel.profiling import feature_profile
        from .security_metrics import record_breaker_event
        with feature_span("security.breaker.trip", {"rule": alert.rule}), feature_profile({
            "feature": "runtime_security",
            "operation": "breaker_trip",
            "domain": "runtime",
        }):
            self._execute_trip_impl(alert, record_breaker_event)

    def _execute_trip_impl(self, alert: Alert, record_breaker_event) -> None:
        record_breaker_event("trip")
        ok = True
        if self._kill is not None:
            try:
                result = self._kill()
                ok = True if result is None else bool(result)
            except Exception as e:
                ok = False
                log.error(f"security breaker kill failed task={self.task_id}: {e}")
        self._kill_result = ok
        record_breaker_event("kill_ok" if ok else "kill_fail")
        try:
            self._revoke(self.task_id)
            record_breaker_event("revoke_ok")
        except Exception as e:
            record_breaker_event("revoke_fail")
            log.error(f"security breaker revoke failed task={self.task_id}: {e}")
        log.error(
            f"SECURITY ALERT [CRITICAL] task={self.task_id} "
            f"rule={alert.rule} desc={alert.description} killed={ok}")

    def close(self) -> None:
        forget = getattr(self._engine, "forget", None)
        if callable(forget):
            forget(self.task_id)


class AlertStreamHub:

    def __init__(self):
        self._lock = threading.Lock()
        self._listeners: dict[str, list] = {}

    def register(self, task_id: str, breaker: SecurityCircuitBreaker) -> None:
        if not task_id:
            return
        with self._lock:
            items = self._listeners.setdefault(task_id, [])
            if breaker not in items:
                items.append(breaker)

    def unregister(self, task_id: str, breaker: SecurityCircuitBreaker) -> None:
        if not task_id:
            return
        with self._lock:
            items = self._listeners.get(task_id)
            if not items:
                return
            if breaker in items:
                items.remove(breaker)
            if not items:
                self._listeners.pop(task_id, None)

    def publish(self, event: dict) -> int:
        if not isinstance(event, dict):
            return 0
        if str(event.get("kind") or "") == "security_alert":
            return 0
        task_id = str(event.get("task_id") or "")
        if not task_id:
            return 0
        with self._lock:
            targets = list(self._listeners.get(task_id, ()))
        tripped = 0
        for breaker in targets:
            try:
                if breaker.process_event(event):
                    tripped += 1
            except Exception as e:
                log.error(f"security stream dispatch failed task={task_id}: {e}")
        return tripped


def audit_event_to_dict(event: Any) -> dict:
    detail = getattr(event, "detail", {})
    return {
        "ts": getattr(event, "ts", ""),
        "task_id": getattr(event, "task_id", ""),
        "kind": getattr(getattr(event, "kind", ""), "value", getattr(event, "kind", "")),
        "outcome": getattr(event, "outcome", ""),
        "host": getattr(event, "host", ""),
        "method": getattr(event, "method", ""),
        "path": getattr(event, "path", ""),
        "detail": detail if isinstance(detail, dict) else {},
    }


class StreamingAuditListener:

    _grape_streaming_audit = True

    def __init__(self, inner, hub: AlertStreamHub | None = None):
        self._inner = inner
        self._hub = hub if hub is not None else get_alert_stream_hub()

    def _dispatch(self, event, call_payload=None) -> None:
        if self._inner is not None:
            try:
                inner_log = getattr(self._inner, "log", None)
                if call_payload is not None and callable(self._inner):
                    self._inner(*call_payload)
                elif callable(inner_log):
                    inner_log(event)
                elif callable(self._inner):
                    detail = getattr(event, "detail", {}) or {}
                    self._inner(
                        detail.get("op", "") if isinstance(detail, dict) else "",
                        getattr(event, "task_id", "") or "",
                        getattr(event, "outcome", "") or "",
                        int(detail.get("duration_ms", 0) or 0) if isinstance(detail, dict) else 0,
                        detail if isinstance(detail, dict) else {})
            except Exception as e:
                log.error(f"streaming audit inner log failed: {e}")
        try:
            self._hub.publish(audit_event_to_dict(event))
        except Exception as e:
            log.error(f"streaming audit dispatch failed: {e}")

    def log(self, event) -> None:
        self._dispatch(event)

    def __call__(self, op: str, task_id: str, outcome: str,
                 duration_ms: int, detail: dict | None = None):
        from src.domains.runtime.agents.common.audit import (
            AuditEvent, AuditKind, now_iso,
        )
        event = AuditEvent(
            ts=now_iso(), task_id=task_id or "",
            kind=AuditKind.SANDBOX_ACCESS, outcome=outcome,
            detail={"op": op, "duration_ms": duration_ms, **(detail or {})})
        call_payload = ((op, task_id, outcome, duration_ms, detail)
                        if callable(self._inner) else None)
        self._dispatch(event, call_payload)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def wrap_streaming_audit(audit, hub: AlertStreamHub | None = None):
    if audit is None or getattr(audit, "_grape_streaming_audit", False):
        return audit
    if not (callable(getattr(audit, "log", None)) or callable(audit)):
        return audit
    return StreamingAuditListener(audit, hub)


_hub_lock = threading.Lock()
_default_hub: AlertStreamHub | None = None


def get_alert_stream_hub() -> AlertStreamHub:
    global _default_hub
    if _default_hub is None:
        with _hub_lock:
            if _default_hub is None:
                _default_hub = AlertStreamHub()
    return _default_hub
