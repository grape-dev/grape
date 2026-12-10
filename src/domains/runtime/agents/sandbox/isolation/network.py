from __future__ import annotations

import http.server
import ipaddress
import logging
import os
import re
import socket
import socketserver
import struct
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

log = logging.getLogger("devops-bot")



class NetworkIsolation(Protocol):

    def start(self, task_id: str) -> None:
        ...

    def stop(self) -> None:
        ...

    def env(self) -> dict[str, str]:
        ...

    def is_running(self) -> bool: ...

    def socket_mount_path(self) -> str:
        ...


_CONNECT_TIMEOUT = 30
_TUNNEL_IDLE_TIMEOUT = 300

_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "proxy-connection",
    "te", "trailer", "transfer-encoding", "upgrade",
})

_PROXY_ENV_KEYS = [
    "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
    "ALL_PROXY", "all_proxy",
    "GRPC_PROXY", "grpc_proxy",
    "BUN_HTTP_PROXY",
]

_NO_PROXY_VALUES = "127.0.0.1,localhost,::1"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# ===== 拒绝列表分级（skill egress Phase 1+2）=====
# 绝对拒绝——永不可覆盖

_ABSOLUTE_DENIED = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
]

# 默认拒绝——Phase 1+2 无管理员例外，命中即拒绝
# Phase 3: 查询 admin_exceptions (scope/ttl/审批记录)
_DEFAULT_DENIED = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
]

_CLOUD_METADATA_ADDRESSES = [
    "100.100.100.200",
    "168.63.129.16",
    "192.0.0.192",
]

_SENSITIVE_QUERY = re.compile(
    r"(token|key|secret|password|access_token|private_token|ak|sk)=([^&]+)",
    re.IGNORECASE,
)

# SNI 窥探上限
_MAX_CLIENTHELLO_SIZE = 16384

_MAX_STATUS_LINE = 1024
_MAX_RESPONSE_HEADERS = 8192


def _is_loopback_host(host: str) -> bool:
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _remove_from_csv(csv_str: str, value: str) -> str:
    parts = [p.strip() for p in csv_str.split(",")]
    parts = [p for p in parts if p and p != value]
    return ",".join(parts)



def _normalize_ip(ip_str: str) -> ipaddress._BaseAddress:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def _check_ip_deny_lists(ip: ipaddress._BaseAddress) -> tuple[bool, str]:
    for network in _ABSOLUTE_DENIED:
        if ip in network:
            return False, f"address in absolute deny list {network}"
    for network in _DEFAULT_DENIED:
        if ip in network:
            return False, f"address in default deny list {network} (internal network)"
    for addr in _CLOUD_METADATA_ADDRESSES:
        if str(ip) == addr:
            return False, "cloud metadata address"
    return True, "ok"



def match_domain(host: str, pattern: str) -> bool:
    host = host.lower()
    pattern = pattern.lower()
    if pattern.startswith("*."):
        suffix = pattern[2:]
        if "." not in suffix or suffix.startswith(".") or suffix.endswith("."):
            return False
        host_base = host.split(":")[0]
        return host_base.endswith("." + suffix)
    host_base = host.split(":")[0]
    pattern_base = pattern.split(":")[0]
    return host_base == pattern_base



def check_resolved_address(host: str, port: int) -> tuple[bool, str, str]:
    try:
        ip = _normalize_ip(host)
        ok, reason = _check_ip_deny_lists(ip)
        return ok, reason, str(ip)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror as e:
        return False, f"DNS resolution failed: {e}", ""
    resolved_ip = ""
    for family, _, _, _, sockaddr in infos:
        ip_str = str(sockaddr[0])
        try:
            ip = _normalize_ip(ip_str)
        except ValueError:
            continue
        ok, reason = _check_ip_deny_lists(ip)
        if not ok:
            return False, f"resolved to {ip_str}: {reason}", ""
        if not resolved_ip:
            resolved_ip = ip_str
    if not resolved_ip:
        return False, "no valid IP resolved", ""
    return True, "ok", resolved_ip



def strip_hop_by_hop_headers(headers: dict) -> dict:
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP}


def check_request_smuggling(headers: dict) -> tuple[bool, str]:
    has_cl = any(k.lower() == "content-length" for k in headers)
    has_te = any(k.lower() == "transfer-encoding" for k in headers)
    if has_cl and has_te:
        return False, "Content-Length and Transfer-Encoding both present (smuggling risk)"
    return True, "ok"


def sanitize_path(path: str) -> str:
    def _redact(m: re.Match) -> str:
        return f"{m.group(1)}=[REDACTED]"
    return _SENSITIVE_QUERY.sub(_redact, path)



def _extract_sni(client_socket: socket.socket) -> tuple[str | None, bytes]:
    try:
        buf = b""
        # 1. 读 TLS record header（5 bytes: type=0x16, version 2B, length 2B）
        while len(buf) < 5:
            chunk = client_socket.recv(5 - len(buf))
            if not chunk:
                return None, b""
            buf += chunk

        if buf[0] != 0x16:
            return None, buf

        record_len = struct.unpack("!H", buf[3:5])[0]
        if record_len == 0:
            return None, b""

        while len(buf) < 5 + record_len and len(buf) < _MAX_CLIENTHELLO_SIZE:
            need = min(5 + record_len - len(buf), 65536)
            chunk = client_socket.recv(need)
            if not chunk:
                return None, b""
            buf += chunk

        if len(buf) >= _MAX_CLIENTHELLO_SIZE:
            return None, buf

        record_data = buf[5:5 + record_len]

        if len(record_data) < 4:
            return None, b""
        hs_type = record_data[0]
        if hs_type != 0x01:
            return None, b""
        hs_len = struct.unpack("!I", b"\x00" + record_data[1:4])[0]

        while len(record_data) < 4 + hs_len and len(buf) < _MAX_CLIENTHELLO_SIZE:
            if len(buf) >= 5 + record_len + 5:
                next_record_len = struct.unpack("!H", buf[5 + record_len + 3:5 + record_len + 5])[0]
                need = min(5 + record_len + 5 + next_record_len - len(buf), 65536)
            else:
                need = 5 + record_len + 5 - len(buf)
            if need <= 0:
                break
            chunk = client_socket.recv(min(need, 65536))
            if not chunk:
                return None, b""
            buf += chunk

        if len(buf) >= _MAX_CLIENTHELLO_SIZE:
            return None, buf

        hello = record_data[4:4 + hs_len]
        if len(hello) < 38:
            return None, b""

        offset = 34
        session_id_len = hello[offset]
        offset += 1 + session_id_len

        if offset + 2 > len(hello):
            return None, b""
        cs_len = struct.unpack("!H", hello[offset:offset + 2])[0]
        offset += 2 + cs_len

        if offset + 1 > len(hello):
            return None, b""
        cm_len = hello[offset]
        offset += 1 + cm_len

        if offset + 2 > len(hello):
            return None, buf
        ext_total = struct.unpack("!H", hello[offset:offset + 2])[0]
        offset += 2

        # 遍历 extensions 找 SNI (type=0x0000)
        ext_end = offset + ext_total
        while offset + 4 <= ext_end and offset + 4 <= len(hello):
            ext_type = struct.unpack("!H", hello[offset:offset + 2])[0]
            ext_len = struct.unpack("!H", hello[offset + 2:offset + 4])[0]
            offset += 4
            if offset + ext_len > len(hello):
                break
            if ext_type == 0x0000:
                ext_data = hello[offset:offset + ext_len]
                if len(ext_data) < 2:
                    break
                snl_len = struct.unpack("!H", ext_data[0:2])[0]
                snl_offset = 2
                while snl_offset + 3 <= len(ext_data) and snl_offset < 2 + snl_len:
                    name_type = ext_data[snl_offset]
                    name_len = struct.unpack("!H", ext_data[snl_offset + 1:snl_offset + 3])[0]
                    snl_offset += 3
                    if name_type == 0 and snl_offset + name_len <= len(ext_data):
                        return ext_data[snl_offset:snl_offset + name_len].decode("ascii", errors="replace"), buf
                    snl_offset += name_len
                break
            offset += ext_len

        return None, buf
    except Exception:
        return None, b""



class _WhitelistProxyHandler(http.server.BaseHTTPRequestHandler):

    _task_id: str = ""
    _whitelist: list[str] = []
    _audit_log = None
    _leaked_tokens: list[tuple[str, str]] = []
    # local_gateway 端口级白名单——仅声明的端口允许访问 127.0.0.1
    _local_gateway_ports: set[int] = set()
    _egress_policy: Any = None
    _rate_limiter: Any = None

    def setup(self):
        super().setup()
        self._task_id_inst = self._task_id
        self._whitelist_inst = list(self._whitelist)
        self._audit_log_inst = self._audit_log
        self._local_gateway_ports_inst = set(self._local_gateway_ports)
        self._leaked_tokens_inst = list(self._leaked_tokens)
        self._egress_policy_inst = self._egress_policy
        self._rate_limiter_inst = self._rate_limiter

    def do_CONNECT(self):
        host, port = self._parse_target(self.path)
        start = time.monotonic()
        decision = self._check_request(host, port, is_https=True)

        if not decision["allowed"]:
            self._audit("CONNECT", host, self.path, decision, start, 403)
            self._send_denial(403, host, decision["reason"])
            return

        try:
            # P0-8 修复：用 DNS 校验时解析的 IP 连接，避免 TOCTOU 重绑定
            _connect_host = decision.get("resolved_ip", host)
            upstream = socket.create_connection((_connect_host, port), timeout=_CONNECT_TIMEOUT)
            upstream.settimeout(None)
        except Exception as e:
            self._audit("CONNECT", host, self.path,
                        {"allowed": True, "reason": f"connect failed: {e}"}, start, 502)
            self.send_error(502, f"Failed to connect to {host}: {e}")
            return

        self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

        # SNI 校验——读 ClientHello，提取 SNI，校验与 CONNECT host 一致
        # 只对 skill egress 来源的请求做（admin 白名单来源已信任，跳过 SNI 校验）
        sni_buffered = b""
        if decision.get("source", "").startswith("skill"):
            sni, sni_buffered = _extract_sni(self.connection)
            if sni is not None:
                if sni.lower() != host.lower():
                    upstream.close()
                    sni_decision = {"allowed": False,
                                    "reason": f"SNI mismatch: {sni} != {host}",
                                    "source": "skill"}
                    self._audit("CONNECT", host, self.path, sni_decision, start, 403)
                    self._send_denial(403, host, sni_decision["reason"])
                    self.close_connection = True
                    return
            else:
                # SNI 不可见（ECH / 非 TLS / 分片超限）→ fail-closed
                upstream.close()
                sni_decision = {"allowed": False,
                                "reason": "SNI not visible (ECH or non-TLS or fragmented)",
                                "source": "skill"}
                self._audit("CONNECT", host, self.path, sni_decision, start, 403)
                self._send_denial(403, host, sni_decision["reason"])
                self.close_connection = True
                return
            if sni_buffered:
                upstream.sendall(sni_buffered)

        self._audit("CONNECT", host, self.path,
                    {"allowed": True, "reason": "whitelist match",
                     "source": decision.get("source", "")}, start, 200)
        self._tunnel(self.connection, upstream)
        self.close_connection = True

    def do_GET(self): self._proxy_http("GET")
    def do_POST(self): self._proxy_http("POST")
    def do_PUT(self): self._proxy_http("PUT")
    def do_DELETE(self): self._proxy_http("DELETE")
    def do_PATCH(self): self._proxy_http("PATCH")
    def do_HEAD(self): self._proxy_http("HEAD")

    def _proxy_http(self, method: str):
        host, port = self._parse_target_from_headers()
        if not host:
            self.send_error(400, "Missing Host header")
            return
        start = time.monotonic()
        decision = self._check_request(host, port or 80, method=method, is_https=False)

        if not decision["allowed"]:
            self._audit(method, host, self.path, decision, start, 403)
            self._send_denial(403, host, decision["reason"])
            return

        try:
            # P0-8 修复：用 DNS 校验时解析的 IP 连接，避免 TOCTOU 重绑定
            _connect_host = decision.get("resolved_ip", host)
            upstream = socket.create_connection((_connect_host, port or 80), timeout=_CONNECT_TIMEOUT)
        except Exception as e:
            self._audit(method, host, self.path,
                        {"allowed": True, "reason": f"connect failed: {e}"}, start, 502)
            self.send_error(502, f"Failed to connect: {e}")
            return

        path = self.path
        if path.startswith("http://") or path.startswith("https://"):
            from urllib.parse import urlparse as _urlparse
            _parsed = _urlparse(path)
            path = _parsed.path or "/"
            if _parsed.query:
                path += "?" + _parsed.query
        req_line = f"{method} {path} HTTP/1.1\r\n"
        headers = strip_hop_by_hop_headers(dict(self.headers))
        ok, reason = check_request_smuggling(headers)
        if not ok:
            self.send_error(400, reason)
            return
        header_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        upstream.sendall((req_line + header_lines + "\r\n").encode())

        # 转发 body（max_body 流式计数——仅 skill egress 来源做）
        rule = decision.get("rule")
        if rule:
            # skill egress 来源——做 max_body 校验
            cl = int(self.headers.get("Content-Length", 0))
            if cl > 0:
                max_body = rule.max_body
                transferred = 0
                remaining = cl
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    transferred += len(chunk)
                    if transferred > max_body:
                        upstream.close()
                        body_decision = {"allowed": False,
                                         "reason": f"max_body exceeded {max_body}",
                                         "source": "skill"}
                        self._audit(method, host, path, body_decision, start, 413)
                        self._send_denial(413, host, body_decision["reason"])
                        return
                    upstream.sendall(chunk)
                    remaining -= len(chunk)
        else:
            # admin 白名单来源——BUG-16 修复：加 max_body 校验（10MB 上限）
            _ADMIN_MAX_BODY = 10 * 1024 * 1024
            cl = int(self.headers.get("Content-Length", 0))
            if cl > _ADMIN_MAX_BODY:
                self._audit(method, host, path,
                            {"allowed": False, "reason": f"admin max_body exceeded {_ADMIN_MAX_BODY}",
                             "source": "admin"}, 0, 413)
                self._send_denial(413, host, f"admin max_body exceeded {_ADMIN_MAX_BODY}")
                return
            if cl > 0:
                upstream.sendall(self.rfile.read(cl))

        # 转发响应
        # redirect 校验——仅 skill egress 来源且 redirect=none 时做
        if rule and rule.redirect == "none":
            status_code, buffered = self._read_status_line(upstream)
            if status_code == -1:
                upstream.close()
                err_decision = {"allowed": False,
                                "reason": "failed to read upstream status line",
                                "source": "skill"}
                self._audit(method, host, path, err_decision, start, 502)
                self.send_error(502, "Failed to read upstream response")
                return
            if 300 <= status_code < 400:
                upstream.close()
                redir_decision = {"allowed": False,
                                  "reason": f"redirect denied (status {status_code})",
                                  "source": "skill"}
                self._audit(method, host, path, redir_decision, start, 403)
                self._send_denial(403, host, redir_decision["reason"])
                return
            if buffered:
                self.connection.sendall(buffered)
            self._tunnel(upstream, self.connection)
        else:
            # redirect 允许或 admin 来源——直接 _tunnel 字节流（现有行为不变）
            self._tunnel(upstream, self.connection)

        self._audit(method, host, path,
                    {"allowed": True, "reason": "whitelist match",
                     "source": decision.get("source", "")}, start, 200)
        self.close_connection = True

    def _read_status_line(self, upstream: socket.socket) -> tuple[int, bytes]:
        buf = b""
        upstream.settimeout(10)
        try:
            while b"\r\n" not in buf:
                if len(buf) > _MAX_STATUS_LINE:
                    return -1, buf
                chunk = upstream.recv(4096)
                if not chunk:
                    return -1, buf
                buf += chunk
        finally:
            upstream.settimeout(None)

        line_end = buf.index(b"\r\n") + 2
        status_line = buf[:line_end]
        remaining = buf[line_end:]

        try:
            parts = status_line.split(b" ", 2)
            status_code = int(parts[1])
        except (IndexError, ValueError):
            return -1, buf

        return status_code, remaining

    def _parse_target(self, connect_path: str) -> tuple[str, int]:
        parts = connect_path.split(":")
        host = parts[0]
        port = int(parts[1]) if len(parts) > 1 else 443
        return host, port

    def _parse_target_from_headers(self) -> tuple[str, int | None]:
        host_header = self.headers.get("Host", "")
        if ":" in host_header:
            host, port_str = host_header.rsplit(":", 1)
            try:
                return host, int(port_str)
            except ValueError:
                return host, None
        return host_header, None


    def _check_request(self, host: str, port: int, method: str = "",
                       is_https: bool = False) -> dict:
        deny = self._check_deny_lists(host, port)
        if not deny["allowed"]:
            return deny
        resolved_ip = deny.get("resolved_ip", "")

        admin = self._check_admin_whitelist(host, port)
        if admin["allowed"]:
            if resolved_ip:
                admin["resolved_ip"] = resolved_ip
            return admin

        skill = self._check_skill_egress(host, port)
        if not skill["allowed"]:
            return skill
        if resolved_ip:
            skill["resolved_ip"] = resolved_ip

        if not is_https and method:
            l7 = self._check_l7(skill["rule"], method, getattr(self, "path", "/"))
            if not l7["allowed"]:
                return l7

        if self._rate_limiter_inst:
            ok, reason = self._rate_limiter_inst.check_request(host)
            if not ok:
                return {"allowed": False, "reason": reason, "source": "skill"}

        return skill

    def _check_deny_lists(self, host: str, port: int) -> dict:
        normalized_host = host
        try:
            ip = _normalize_ip(host)
            if isinstance(ip, ipaddress.IPv4Address) and str(ip) != host:
                normalized_host = str(ip)
        except ValueError:
            pass

        if _is_loopback_host(normalized_host):
            if self._local_gateway_ports_inst and port in self._local_gateway_ports_inst:
                if normalized_host == host:
                    return {"allowed": True, "reason": "local_gateway port match",
                            "source": "admin:engine", "resolved_ip": "127.0.0.1"}
                return {"allowed": False,
                        "reason": f"IPv4-mapped {host} -> {normalized_host} in absolute deny list"}
            return {"allowed": False, "reason": f"loopback address {normalized_host} in absolute deny list"}

        try:
            ip = _normalize_ip(host)
            ok, reason = _check_ip_deny_lists(ip)
            if not ok:
                return {"allowed": False, "reason": reason}
            return {"allowed": True, "reason": "passed deny lists",
                    "resolved_ip": str(ip)}
        except ValueError:
            pass

        ok, reason, resolved_ip = check_resolved_address(host, port)
        if not ok:
            return {"allowed": False, "reason": f"DNS guard: {reason}"}

        return {"allowed": True, "reason": "passed deny lists",
                "resolved_ip": resolved_ip}

    def _check_admin_whitelist(self, host: str, port: int) -> dict:
        matched = False
        source = "admin:db"

        for pattern in self._whitelist_inst:
            if match_domain(host, pattern):
                matched = True
                break
        if not matched:
            return {"allowed": False, "reason": "not in admin whitelist"}

        # 判断来源——用于审计细分
        # grape host
        server_url = os.environ.get("GRAPE_SERVER_URL", "") or os.environ.get("RUNTIME_SERVER_URL", "")
        if server_url:
            _grape_host = urlparse(server_url).hostname or ""
            if _grape_host and match_domain(host, _grape_host):
                source = "admin:grape"

        # 引擎 LLM API 域名——在 NetworkProxy.start() 合并到 whitelist 时不标记来源
        # 这里简化：非 grape 的管理员白名单域名标 admin:engine
        if source == "admin:db" and not _is_loopback_host(host):
            source = "admin:engine"


        return {"allowed": True, "reason": "admin whitelist match",
                "source": source}

    def _check_skill_egress(self, host: str, port: int) -> dict:
        if not self._egress_policy_inst:
            return {"allowed": False, "reason": "no skill egress policy",
                    "source": "skill"}

        policy = self._egress_policy_inst
        for rule in policy.rules:
            if rule.type == "domain":
                if host.lower() != rule.host.lower():
                    continue
            elif rule.type == "ip":
                try:
                    rule_ip = _normalize_ip(rule.host)
                    target_ip = _normalize_ip(host)
                    if rule_ip != target_ip:
                        continue
                except ValueError:
                    continue
            else:
                continue

            if port not in rule.ports:
                continue

            return {"allowed": True, "reason": "skill egress match",
                    "source": "skill", "rule": rule,
                    "skill_id": self._egress_policy_inst.skill_id,
                    "skill_digest": self._egress_policy_inst.skill_digest}

        return {"allowed": False, "reason": f"host '{host}:{port}' not in skill egress rules",
                "source": "skill",
                "skill_id": getattr(self._egress_policy_inst, "skill_id", "unknown"),
                "skill_digest": getattr(self._egress_policy_inst, "skill_digest", "")}

    def _check_l7(self, rule, method: str, path: str) -> dict:
        from ..isolation.policy import check_method, check_path_prefix

        if not check_method(rule, method):
            return {"allowed": False, "reason": f"method '{method}' not allowed",
                    "source": "skill"}

        if not check_path_prefix(rule.path_prefix, path):
            return {"allowed": False, "reason": f"path '{path}' not in prefix '{rule.path_prefix}'",
                    "source": "skill"}

        return {"allowed": True, "reason": "L7 check passed",
                "source": "skill", "rule": rule}

    def _tunnel(self, client: socket.socket, upstream: socket.socket):
        rate_limiter = self._rate_limiter_inst

        def pipe(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    if rate_limiter:
                        ok, reason = rate_limiter.check_bytes(len(data))
                        if not ok:
                            log.warning(f"rate_limiter byte limit: {reason}")
                            break
                    dst.sendall(data)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t = threading.Thread(target=pipe, args=(client, upstream), daemon=True)
        t.start()
        pipe(upstream, client)
        t.join()

    def _send_denial(self, code: int, host: str, reason: str):
        body = f'{{"error": "denied", "host": "{host}", "reason": "{reason}"}}'
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def _audit(self, method: str, host: str, path: str, decision: dict,
               start: float, status: int):
        if self._audit_log_inst:
            try:
                from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind, now_iso
                self._audit_log_inst.log(AuditEvent(
                    ts=now_iso(),
                    task_id=self._task_id_inst,
                    kind=AuditKind.NETWORK_DECISION,
                    outcome="allow" if decision.get("allowed") else "deny",
                    host=host,
                    method=method,
                    path=sanitize_path(path),
                    detail={
                        "reason": decision.get("reason", ""),
                        "status": status,
                        "latency_ms": int((time.monotonic() - start) * 1000),
                        "destination_port": self._parse_target(self.path)[1] if method == "CONNECT"
                            else (self._parse_target_from_headers()[1] or 80),
                        # skill egress Phase 1+2 审计增强
                        "source": decision.get("source", ""),
                        "skill_id": decision.get("skill_id", "unknown"),
                        "skill_digest": decision.get("skill_digest", ""),
                        "resolved_ip": decision.get("resolved_ip", ""),
                    },
                ))
            except Exception:
                # Phase 3 fail-closed：审计写入失败 → 断连
                log.error(
                    f"audit write failed for task={self._task_id_inst}, "
                    f"closing connection (fail-closed)")
                try:
                    self.connection.close()
                except Exception:
                    pass

    def log_message(self, format, *args):
        pass



class _UnixSocketBridge(threading.Thread):

    def __init__(self, socket_path: str, proxy_port: int):
        super().__init__(daemon=True)
        self.socket_path = socket_path
        self.proxy_port = proxy_port
        self._server: socketserver.ThreadingUnixStreamServer | None = None
        self._ready = threading.Event()

    def run(self):
        try:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
            self._server = socketserver.ThreadingUnixStreamServer(
                self.socket_path, self._make_handler())
            self._server.daemon_threads = True
            self._ready.set()
            self._server.serve_forever()
        except Exception as e:
            log.error(f"UnixSocketBridge failed: {e}")
            self._ready.set()

    def _make_handler(self):
        proxy_port = self.proxy_port

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    upstream = socket.create_connection(
                        ("127.0.0.1", proxy_port), timeout=10)
                except Exception:
                    return

                def pipe(src, dst):
                    try:
                        while True:
                            data = src.recv(65536)
                            if not data:
                                break
                            dst.sendall(data)
                    except Exception:
                        pass
                    finally:
                        try:
                            dst.shutdown(socket.SHUT_WR)
                        except Exception:
                            pass

                t = threading.Thread(target=pipe, args=(self.request, upstream), daemon=True)
                t.start()
                pipe(upstream, self.request)
                t.join()

        return Handler

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)



class _WhitelistCache:

    _instance: "_WhitelistCache | None" = None
    _lock = threading.Lock()

    def __new__(cls):
        obj = super().__new__(cls)
        obj._domains = set()  # type: ignore[attr-defined]
        obj._loaded = False  # type: ignore[attr-defined]
        obj._load_error = False
        return obj

    @classmethod
    def get(cls) -> "_WhitelistCache":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def load(self) -> set[str]:
        if not self._loaded:
            with self._lock:
                if not self._loaded:
                    self._do_load()
        return set(self._domains)

    def refresh(self) -> None:
        t = threading.Thread(target=self._refresh_sync, daemon=True)
        t.start()

    def _refresh_sync(self) -> None:
        with self._lock:
            self._do_load()

    def _do_load(self) -> None:
        try:
            import requests
            server_url = os.environ.get("GRAPE_SERVER_URL", "") or os.environ.get("RUNTIME_SERVER_URL", "")
            token = os.environ.get("RUNTIME_TOKEN", "")
            if server_url and token:
                resp = requests.get(
                    f"{server_url}/api/runtime/whitelist",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=5,
                )
                if resp.status_code == 200:
                    domains = resp.json().get("domains", [])
                    self._domains = set(domains)
                    self._loaded = True
                    log.info(f"WhitelistCache loaded from API: {len(self._domains)} domains")
                    return
            from src.domains.mgmt import public as _mg_wl
            self._domains = {d for d in _mg_wl.engine_sandbox_whitelist_domains("*") if d}
            self._loaded = True
            log.info(f"WhitelistCache loaded from DB fallback: {len(self._domains)} domains")
        except Exception as e:
            log.warning(f"WhitelistCache load failed: {e}")
            if not self._loaded:
                # BUG-14 修复：加载失败时标记 _load_error，但仍设 _loaded=True 防止重试风暴
                # 调用方（NetworkProxy.start）检查 _load_error 并 fail-closed 报错
                # 原代码设 _loaded=True 空白名单但无 _load_error 标记，调用方无法区分"空白名单"和"加载失败"
                self._domains = set()
                self._load_error = True
                self._loaded = True


class NetworkProxy:

    def __init__(self, whitelist: list[str] | None = None, audit_log=None,
                 local_gateway: str | None = None, egress_policy=None,
                 rate_limiter=None):
        self._whitelist = whitelist or []
        self._audit_log = audit_log
        self._local_gateway = local_gateway
        self._egress_policy = egress_policy
        self._rate_limiter = rate_limiter
        self._proxy_port = 0
        self._server: socketserver.ThreadingTCPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._bridge: _UnixSocketBridge | None = None
        self._socket_path = ""
        self._task_id = ""

    def start(self, task_id: str) -> None:
        from ..errors import NetworkStartupError

        self._task_id = task_id
        import hashlib
        # task_id 为空时用 uuid 兜底——不用 "default"（会污染审计/告警聚合）
        if not task_id:
            import uuid as _uuid
            task_id = f"__untracked__:{_uuid.uuid4().hex[:8]}"
            log.warning(f"empty task_id in NetworkProxy, using generated: {task_id}")
        _safe = re.sub(r"[^a-zA-Z0-9_-]", "", task_id)[:16]
        _hash = hashlib.sha256(task_id.encode()).hexdigest()[:8]
        _uds_dir = os.path.join(os.path.expanduser("~"), ".grape-sandbox-uds")
        os.makedirs(_uds_dir, exist_ok=True)
        self._socket_path = os.path.join(_uds_dir, f"sandbox-{_safe}-{_hash}.sock")

        wl = list(self._whitelist)
        server_url = os.environ.get("GRAPE_SERVER_URL", "") or os.environ.get("RUNTIME_SERVER_URL", "")
        if server_url:
            parsed = urlparse(server_url)
            host = parsed.hostname or ""
            if host and host not in wl:
                wl.append(host)
        if "127.0.0.1" not in wl:
            wl.append("127.0.0.1")
        from src.domains.runtime.agents.sandbox.config_sync import get_config_sync
        extra_wl = get_config_sync().get("extra_whitelist")
        if extra_wl:
            for domain in extra_wl.split(","):
                domain = domain.strip()
                if domain and domain not in wl:
                    wl.append(domain)
        # DB grape_t_engine_sandbox_whitelist 表的官方域名从内存缓存读（异步加载 + 线程锁）
        # 避免每次 start() 都同步查 DB
        _wl_cache = _WhitelistCache.get()
        for domain in _wl_cache.load():
            if domain not in wl:
                wl.append(domain)
        if getattr(_wl_cache, '_load_error', False):
            raise RuntimeError("WhitelistCache load failed — refusing to start NetworkProxy with empty whitelist (fail-closed)")

        if self._egress_policy:
            log.info(
                f"egress policy active: task={task_id} "
                f"skill_id={self._egress_policy.skill_id} "
                f"rules={len(self._egress_policy.rules)} "
                f"digest={self._egress_policy.skill_digest}")
        # feature flag 状态写审计
        egress_enabled = bool(os.environ.get("SANDBOX_EGRESS_ENABLED"))
        if self._audit_log:
            try:
                from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind, now_iso
                self._audit_log.log(AuditEvent(
                    ts=now_iso(),
                    task_id=task_id,
                    kind=AuditKind.NETWORK_DECISION,
                    outcome="egress_config",
                    detail={
                        "egress_enabled": egress_enabled,
                        "has_policy": self._egress_policy is not None,
                        "rules_count": len(self._egress_policy.rules) if self._egress_policy else 0,
                    },
                ))
            except Exception:
                pass

        # 创建 per-instance handler 子类
        # local_gateway 端口级白名单——只允许声明的端口访问回环地址
        _gw_ports: set[int] = set()
        if self._local_gateway:
            try:
                _gw_host, _gw_port_str = self._local_gateway.rsplit(":", 1)
                _gw_port = int(_gw_port_str)
                if not _is_loopback_host(_gw_host):
                    raise NetworkStartupError(
                        f"local_gateway must be loopback: {self._local_gateway}")
                _gw_ports.add(_gw_port)
                log.info(f"local_gateway: {self._local_gateway} for task={task_id} "
                         f"(allowed loopback ports: {_gw_ports})")
            except NetworkStartupError:
                raise
            except Exception as e:
                raise NetworkStartupError(
                    f"local_gateway parse failed: {self._local_gateway}: {e}")
        handler = type(
            f"Handler_{_hash}",
            (_WhitelistProxyHandler,),
            {
                "_task_id": task_id,
                "_whitelist": wl,
                "_audit_log": self._audit_log,
                "_leaked_tokens": [],
                "_local_gateway_ports": _gw_ports,
                "_egress_policy": self._egress_policy,
                "_rate_limiter": self._rate_limiter,
            },
        )

        try:
            self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
            self._server.daemon_threads = True
            self._proxy_port = self._server.server_address[1]
            self._server_thread = threading.Thread(
                target=self._server.serve_forever, daemon=True)
            self._server_thread.start()

            self._bridge = _UnixSocketBridge(self._socket_path, self._proxy_port)
            self._bridge.start()
            if not self._bridge._ready.wait(timeout=2):
                raise NetworkStartupError("UnixSocketBridge startup timeout")
            if not os.path.exists(self._socket_path):
                raise NetworkStartupError(f"socket file not created: {self._socket_path}")
        except Exception as e:
            self.stop()
            raise NetworkStartupError(f"proxy start failed: {e}") from e

        log.info(
            f"sandbox proxy started: task={task_id} "
            f"port={self._proxy_port} socket={self._socket_path}")

    def stop(self) -> None:
        if self._bridge:
            self._bridge.stop()
            self._bridge = None
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._socket_path and os.path.exists(self._socket_path):
            try:
                os.unlink(self._socket_path)
            except Exception:
                pass
        if self._task_id:
            log.info(f"sandbox proxy stopped: task={self._task_id}")
            self._task_id = ""

    def env(self) -> dict[str, str]:
        if not self.is_running():
            return {}
        proxy_url = "http://127.0.0.1:8888"
        env = {}
        for key in _PROXY_ENV_KEYS:
            env[key] = proxy_url
        no_proxy = _NO_PROXY_VALUES
        if self._local_gateway:
            for h in _LOOPBACK_HOSTS:
                no_proxy = _remove_from_csv(no_proxy, h)
            if no_proxy != _NO_PROXY_VALUES:
                log.info(f"local_gateway: NO_PROXY 摘除回环 for task={self._task_id} "
                         f"(gateway={self._local_gateway}, no_proxy={no_proxy})")
        env["NO_PROXY"] = no_proxy
        env["no_proxy"] = no_proxy
        env["GIT_SSH_COMMAND"] = "/bin/false"
        return env

    def is_running(self) -> bool:
        return self._server is not None and self._server_thread is not None

    def socket_mount_path(self) -> str:
        return self._socket_path



class NullNetworkIsolation:

    def start(self, task_id: str) -> None: pass
    def stop(self) -> None: pass
    def env(self) -> dict[str, str]: return {}
    def is_running(self) -> bool: return False
    def socket_mount_path(self) -> str: return ""
