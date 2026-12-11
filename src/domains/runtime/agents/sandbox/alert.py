from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Sequence

from .types import AlertSeverity

log = logging.getLogger("devops-bot")



class _AlertConstants:

    SENSITIVE_PATH_PATTERNS = [
        r'\.ssh', r'\.env', r'\.aws', r'\.pem', r'\.key',
        r'id_rsa', r'credentials', r'\.git/config',
    ]
    EXTERNAL_METHODS = {"POST", "PUT"}
    INTERNAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
    R1_WINDOW_SECONDS = 60
    # R1 只认"先读后发"——反序不告警

    HIGH_FREQ_THRESHOLD = 20
    HIGH_FREQ_WINDOW_SECONDS = 60
    HIGH_FREQ_EXCLUDE_HOSTS = {"127.0.0.1", "localhost", "::1"}

    PORT_WHITELIST = {80, 443, 8080, 8443, 3000, 5000}
    PORT_CHECK_EXCLUDE_HOSTS = {"127.0.0.1", "localhost", "::1"}

    # ===== R5 配置漂移——P1 默认关闭 =====
    CONFIG_DRIFT_ENABLED = False

    CMD_PREFIX_STRIP = {"sudo", "env", "timeout", "nohup", "exec"}
    RM_DANGEROUS_FLAGS = {"-rf", "-fr", "-r", "-f"}
    RM_SAFE_PATH_PREFIXES = [
        "/tmp/", "build/", "dist/", "node_modules/",
        "__pycache__/", ".cache/", "vendor/",
    ]
    CRITICAL_PATTERNS = [
        r'git\s+push.*--force',
        r'git\s+push.*\s-f\b',
        r'DROP\s+TABLE',
        r'DROP\s+DATABASE',
    ]

    HIGH_PATTERNS = [
        r'git\s+branch.*-D\s',
        r'git\s+reset\s+--hard',
        r'TRUNCATE\s+TABLE',
        r'rm\s+\.env',
        r'rm\s+.*\.pem',
    ]

    MEDIUM_PATTERNS = [r'rollback', r'git\s+revert']
    LOW_PATTERNS = [r'close.*issue', r'git\s+merge.*--no-ff']

    # ===== get_events_by_task 上限 =====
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


def _check_rm_rf_root(normalized_cmd: str) -> bool:
    if not normalized_cmd:
        return False
    tokens = normalized_cmd.split()
    try:
        rm_idx = tokens.index("rm")
    except ValueError:
        return False

    has_r = False
    has_f = False
    targets: list[str] = []

    for tok in tokens[rm_idx + 1:]:
        if tok.startswith('-') and not tok.startswith('--'):
            flags = set(tok[1:])
            if 'r' in flags:
                has_r = True
            if 'f' in flags:
                has_f = True
        elif tok.startswith('--'):
            continue
        else:
            targets.append(tok)

    if not (has_r and has_f):
        return False

    if not targets:
        return False

    for target in targets:
        norm = os.path.normpath(target) if target else ""
        if not norm or not norm.startswith('/'):
            continue

        is_safe = False
        basename = os.path.basename(norm)
        for safe_prefix in _AlertConstants.RM_SAFE_PATH_PREFIXES:
            if norm.startswith(safe_prefix):
                is_safe = True
                break
            safe_name = safe_prefix.rstrip('/')
            if basename == safe_name:
                is_safe = True
                break
        if not is_safe:
            return True

    return False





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
    # 无 check 字段：如果是 command_guard kind 或无明确来源，宽松接受
    return evt.get("kind") == "command_guard" or not detail.get("score")


def _get_deny_reason(evt: dict) -> str:
    detail = evt.get("detail", {})
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except Exception:
            detail = {}
    return detail.get("reason", "") or detail.get("detail", "")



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

    # 关联：先读后发，60s 窗口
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
        # 滑动窗口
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
    # P2 实现：检查白名单允许 + 预检未拦截 curl 的组合
    # P1 空实现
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
        # 先检查 rm -rf / 变体（词元级判断）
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

    def __init__(self):
        self._rules: list = [
            _rule_r1_data_exfiltration,
            _rule_r2_high_frequency,
            _rule_r3_non_standard_port,
            _rule_r5_config_drift,
            _rule_r6_critical_operation,
            _rule_r7_high_risk_operation,
            _rule_r8_medium_risk_operation,
        ]

    def analyze(self, task_id: str, events: list[dict]) -> list[Alert]:
        if not task_id or not events:
            return []

        all_alerts: list[Alert] = []

        # 先执行 R6/R7/R8（高风险分级）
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

        # 按 fingerprint 去重，保留最高 severity
        return _deduplicate_alerts(all_alerts)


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
