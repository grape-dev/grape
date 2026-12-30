from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import threading
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

log = logging.getLogger("devops-bot")



@dataclass
class EgressRule:
    host: str
    type: str
    ports: list[int]
    methods: list[str] = field(default_factory=lambda: ["GET"])
    path_prefix: str = "/"
    max_body: int = 1048576
    redirect: str = "none"


@dataclass
class EgressPolicy:
    rules: list[EgressRule]
    skill_id: str
    skill_digest: str
    admin_policy: str = "auto_approve"
    rate_limits: dict | None = None
    admin_exceptions: list = field(default_factory=list)



_VALID_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_VALID_TYPES = frozenset({"domain", "ip"})

_DEFAULT_METHODS = ["GET"]
_DEFAULT_PATH_PREFIX = "/"
_DEFAULT_MAX_BODY = 1048576
_DEFAULT_REDIRECT = "none"

_ABSOLUTE_DENIED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
]

_MAX_SINGLE_FILE = 10 * 1024 * 1024
_MAX_PACKAGE_SIZE = 100 * 1024 * 1024
_DIGEST_EXCLUDE_DIRS = frozenset({".git", ".svn", "__pycache__", ".mypy_cache"})
_DIGEST_EXCLUDE_SUFFIXES = frozenset({".pyc", ".pyo", ".DS_Store"})

_digest_cache: dict[str, str] = {}
_digest_cache_lock = threading.Lock()



def compute_skill_package_digest(skill_dir: str) -> str:
    with _digest_cache_lock:
        cached = _digest_cache.get(skill_dir)
        if cached:
            return cached

    all_files = []
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = [d for d in dirs if d not in _DIGEST_EXCLUDE_DIRS]
        for f in files:
            if any(f.endswith(suf) for suf in _DIGEST_EXCLUDE_SUFFIXES):
                continue
            full_path = os.path.join(root, f)
            rel_path = os.path.relpath(full_path, skill_dir).replace(os.sep, "/")
            if os.path.islink(full_path):
                raise ValueError(f"symlink not allowed in skill package: {rel_path}")
            all_files.append((rel_path, full_path))

    all_files.sort(key=lambda x: x[0])

    h = hashlib.sha256()
    total_size = 0

    for rel_path, full_path in all_files:
        file_size = os.path.getsize(full_path)
        if file_size > _MAX_SINGLE_FILE:
            raise ValueError(
                f"file too large: {rel_path} ({file_size} bytes > {_MAX_SINGLE_FILE})")

        total_size += file_size
        if total_size > _MAX_PACKAGE_SIZE:
            raise ValueError(
                f"package too large: total {total_size} bytes > {_MAX_PACKAGE_SIZE}")

        h.update(rel_path.encode("utf-8"))
        h.update(b"\0")
        with open(full_path, "rb") as fh:
            h.update(fh.read())
        h.update(b"\0")

    digest = "sha256:" + h.hexdigest()
    with _digest_cache_lock:
        _digest_cache[skill_dir] = digest

    return digest



def parse_egress_rules(raw: list) -> list[EgressRule]:
    if not isinstance(raw, list):
        raise ValueError("egress must be a list")
    rules = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"egress[{i}]: must be a dict")
        host = str(item.get("host", "")).strip()
        if not host:
            raise ValueError(f"egress[{i}]: host is required")
        type_val = str(item.get("type", "domain")).strip()
        if type_val not in _VALID_TYPES:
            raise ValueError(f"egress[{i}]: type must be 'domain' or 'ip', got '{type_val}'")
        ports_raw = item.get("ports")
        if not isinstance(ports_raw, list) or not ports_raw:
            raise ValueError(f"egress[{i}]: ports is required and must be non-empty list")
        try:
            ports = [int(p) for p in ports_raw]
        except (ValueError, TypeError) as e:
            raise ValueError(f"egress[{i}]: ports must be integers: {e}")
        for p in ports:
            if not (1 <= p <= 65535):
                raise ValueError(f"egress[{i}]: port {p} out of range 1-65535")
        methods_raw = item.get("methods", _DEFAULT_METHODS)
        if not isinstance(methods_raw, list) or not methods_raw:
            raise ValueError(f"egress[{i}]: methods must be non-empty list")
        methods = [str(m).upper() for m in methods_raw]
        for m in methods:
            if m not in _VALID_METHODS:
                raise ValueError(f"egress[{i}]: invalid method '{m}'")
        path_prefix = str(item.get("path_prefix", _DEFAULT_PATH_PREFIX))
        try:
            max_body = int(item.get("max_body", _DEFAULT_MAX_BODY))
        except (ValueError, TypeError) as e:
            raise ValueError(f"egress[{i}]: max_body must be integer: {e}")
        if max_body < 0:
            raise ValueError(f"egress[{i}]: max_body must be non-negative")
        redirect = str(item.get("redirect", _DEFAULT_REDIRECT))
        rules.append(EgressRule(
            host=host, type=type_val, ports=ports,
            methods=methods,
            path_prefix=path_prefix,
            max_body=max_body,
            redirect=redirect,
        ))
    return rules



def normalize_ip(ip_str: str) -> ipaddress._BaseAddress:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def is_absolutely_denied(ip: ipaddress._BaseAddress) -> bool:
    for network in _ABSOLUTE_DENIED_NETWORKS:
        if ip in network:
            return True
    return False


def is_default_denied(ip: ipaddress._BaseAddress) -> bool:
    for network in _DEFAULT_DENIED_NETWORKS:
        if ip in network:
            return True
    return False


_DEFAULT_DENIED_NETWORKS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
]


def check_ip_against_deny_lists(ip_str: str) -> tuple[bool, str]:
    try:
        ip = normalize_ip(ip_str)
    except ValueError as e:
        return False, f"invalid IP: {e}"
    if is_absolutely_denied(ip):
        return False, f"address in absolute deny list"
    if is_default_denied(ip):
        return False, f"address in default deny list (internal network)"
    return True, "ok"



def normalize_path(path: str) -> str:
    decoded = unquote(path)
    parsed = urlparse(decoded)
    p = parsed.path
    parts = []
    for seg in p.split("/"):
        if seg == "..":
            if parts:
                parts.pop()
        elif seg and seg != ".":
            parts.append(seg)
    result = "/" + "/".join(parts)
    if not result.startswith("/"):
        return "/"
    return result


def check_path_prefix(rule_path_prefix: str, path: str) -> bool:
    normalized = normalize_path(path)
    prefix = rule_path_prefix
    if prefix == "/" or prefix == "":
        return True
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    if not prefix.endswith("/"):
        prefix = prefix + "/"
    return normalized.startswith(prefix)



def check_method(rule: EgressRule, method: str) -> bool:
    return method.upper() in rule.methods


def check_port(rule: EgressRule, port: int) -> bool:
    return port in rule.ports



class PolicyEngine:

    def apply(self, skill_name: str, skill_id: int,
              raw_egress: list, skill_md_content: str = "",
              skill_dir: str = "") -> EgressPolicy | None:
        if not raw_egress:
            return None

        try:
            rules = parse_egress_rules(raw_egress)
        except ValueError as e:
            log.warning(f"PolicyEngine: skill '{skill_name}' egress parse failed: {e}")
            return None

        if not rules:
            return None

        skill_digest = ""
        if skill_dir:
            try:
                skill_digest = compute_skill_package_digest(skill_dir)
            except ValueError as e:
                log.warning(f"PolicyEngine: skill '{skill_name}' digest failed: {e}")
                return None
        else:
            skill_digest = "sha256:" + hashlib.sha256(
                skill_md_content.encode("utf-8")).hexdigest()

        db_hash = self._get_db_content_hash(skill_id)
        if db_hash and skill_digest and db_hash != skill_digest:
            log.warning(
                f"PolicyEngine: skill '{skill_name}' digest mismatch: "
                f"db={db_hash} actual={skill_digest}")
            return None

        admin_policy = self._match_admin_policy(skill_name, skill_id)
        if admin_policy in ("manual_approve", "deny"):
            log.info(
                f"PolicyEngine: skill '{skill_name}' admin_policy={admin_policy}, "
                f"egress denied (task runs without egress)")
            return None

        filtered_rules = []
        for rule in rules:
            if rule.type == "ip":
                ok, reason = check_ip_against_deny_lists(rule.host)
                if not ok:
                    log.warning(
                        f"PolicyEngine: skill '{skill_name}' egress rule "
                        f"host={rule.host} rejected: {reason}")
                    continue
            else:
                try:
                    ip = ipaddress.ip_address(rule.host)
                    ok, reason = check_ip_against_deny_lists(rule.host)
                    if not ok:
                        log.warning(
                            f"PolicyEngine: skill '{skill_name}' egress rule "
                            f"host={rule.host} (IP literal in domain type) rejected: {reason}")
                        continue
                except ValueError:
                    pass
            filtered_rules.append(rule)

        if not filtered_rules:
            log.warning(f"PolicyEngine: skill '{skill_name}' all egress rules rejected by deny lists")
            return None

        admin_exceptions = self._query_admin_exceptions(skill_name, skill_digest)

        log.info(
            f"PolicyEngine: skill '{skill_name}' (id={skill_id}) "
            f"applied {len(filtered_rules)} egress rules, digest={skill_digest}, "
            f"policy={admin_policy}, exceptions={len(admin_exceptions)}")

        return EgressPolicy(
            rules=filtered_rules,
            skill_id=str(skill_id) if skill_id else skill_name,
            skill_digest=skill_digest,
            admin_policy=admin_policy,
            admin_exceptions=admin_exceptions,
        )

    def _get_db_content_hash(self, skill_id: int) -> str:
        if not skill_id:
            return ""
        data = self._fetch_skill_egress(skill_id=skill_id)
        return data.get("content_hash", "")

    def _match_admin_policy(self, skill_name: str, skill_id: int) -> str:
        data = self._fetch_skill_egress(skill_name=skill_name, skill_id=skill_id)
        policy = data.get("admin_policy", "")
        return policy if policy else "manual_approve"

    def _query_admin_exceptions(self, skill_name: str,
                                skill_digest: str) -> list:
        data = self._fetch_skill_egress(skill_name=skill_name)
        raw = data.get("admin_exceptions", [])
        exceptions = []
        for item in raw:
            ex_digest = item.get("skill_digest", "")
            scope = item.get("scope", "")
            if scope == "skill" and ex_digest and skill_digest and ex_digest != skill_digest:
                continue
            ports = item.get("ports", [])
            methods = item.get("methods", [])
            if isinstance(ports, str):
                import json
                try:
                    ports = json.loads(ports)
                except Exception:
                    ports = []
            if isinstance(methods, str):
                import json
                try:
                    methods = json.loads(methods)
                except Exception:
                    methods = ["GET"]
            exceptions.append({
                "host": item.get("host", ""), "host_type": item.get("host_type", ""),
                "ports": ports or [], "methods": methods or ["GET"],
                "scope": scope, "scope_target": item.get("scope_target", ""),
            })
        return exceptions

    def _fetch_skill_egress(self, skill_name: str = "", skill_id: int = 0) -> dict:
        import time as _time
        _key = f"{skill_name}:{skill_id}"
        _now = _time.time()
        if not hasattr(self, '_egress_cache'):
            self._egress_cache = {}
        if _key in self._egress_cache and _now - self._egress_cache[_key][1] < 60:
            return self._egress_cache[_key][0]
        try:
            import os as _os
            import requests as _requests
            server_url = _os.environ.get("GRAPE_SERVER_URL", "") or _os.environ.get("RUNTIME_SERVER_URL", "")
            token = _os.environ.get("RUNTIME_TOKEN", "")
            if server_url and token:
                resp = _requests.get(
                    f"{server_url}/api/runtime/skill-egress",
                    params={"skill_name": skill_name, "skill_id": skill_id},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=5,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    self._egress_cache[_key] = (data, _now)
                    return data
            raise Exception("no server_url/token, fallback to DB")
        except Exception:
            pass
        result = {"content_hash": "", "admin_policy": "", "admin_exceptions": []}
        try:
            from src.kernel.bulk_read import reader
            with reader() as _r:
                if skill_id:
                    row = _r.execute(
                        "SELECT content_hash_package FROM skill WHERE id=? AND is_active=1",
                        (int(skill_id),)
                    ).fetchone()
                    if row and row[0]:
                        result["content_hash"] = row[0]
                if skill_name:
                    from src.domains.mgmt import public as _mg_eg2
                    _pol2 = _mg_eg2.egress_policy_for_skill(skill_name) or _mg_eg2.egress_policy_global()
                    if _pol2:
                        result["admin_policy"] = _pol2
                from src.domains.mgmt import public as _mg_exc2
                rows = _mg_exc2.egress_admin_exceptions()
                for r in rows:
                    result["admin_exceptions"].append({
                        "host": r[0], "host_type": r[1], "ports": r[2],
                        "methods": r[3], "scope": r[4], "scope_target": r[5],
                        "skill_digest": r[6],
                    })
        except Exception as e:
            log.warning(f"PolicyEngine: _fetch_skill_egress DB fallback failed: {e}")
        self._egress_cache[_key] = (result, _now)
        return result



def load_skill_egress(skill_name: str, skill_id: int = 0,
                      cwd: str = "") -> EgressPolicy | None:
    if not os.environ.get("SANDBOX_EGRESS_ENABLED"):
        return None

    if not skill_name:
        return None

    skill_md_path = ""
    _cwd_skill_root = ""
    if cwd:
        _cwd_skill_root = os.path.join(cwd, ".skills")
        try:
            from src.domains.runtime.agents.materializer.skill_dir_guard import (
                resolve_skill_dir)
            _cwd_skill_root = resolve_skill_dir(
                _cwd_skill_root, repo_dir=cwd, log_tag="policy")
        except Exception as _ge:  # noqa: BLE001 - 裁决失败降级回原目录并留痕
            log.warning(f"load_skill_egress: skill dir guard degraded: {_ge}")

    _bound_scope = ""
    _bound_owner = ""
    if skill_id:
        try:
            from src.domains.runtime.engine.skill_materialize import resolve_skill_tier
            _tier = resolve_skill_tier(skill_id)
            _bound_scope, _bound_owner = _tier["scope"], _tier["owner_id"]
        except Exception as _te:
            log.warning(f"load_skill_egress: tier resolve failed: {_te}")

    if _cwd_skill_root and _bound_scope and _bound_scope != "official":
        try:
            from src.domains.runtime.engine.skill_materialize import (
                resolve_materialized_dir)
            _bound_md = os.path.join(
                resolve_materialized_dir(
                    _cwd_skill_root, skill_name, _bound_scope, _bound_owner),
                "SKILL.md")
            if os.path.isfile(_bound_md):
                skill_md_path = _bound_md
        except Exception as _be:
            log.warning(f"load_skill_egress: bound tier probe failed: {_be}")

    if not skill_md_path:
        try:
            from src.kernel.config import resolve_official_skill_path
            skill_md_path = resolve_official_skill_path(skill_name)
        except Exception:
            pass

    if not skill_md_path and skill_id:
        try:
            from src.domains.mgmt.public import get_skill_path
            skill_md_path = get_skill_path(skill_id) or ""
        except Exception:
            pass

    if not skill_md_path and _cwd_skill_root:
        try:
            from src.domains.runtime.engine.skill_materialize import (
                resolve_materialized_dir)
            _candidate = os.path.join(
                resolve_materialized_dir(
                    _cwd_skill_root, skill_name, _bound_scope, _bound_owner),
                "SKILL.md")
            if os.path.isfile(_candidate):
                skill_md_path = _candidate
        except Exception as _ce:
            log.warning(f"load_skill_egress: tier materialized probe failed: {_ce}")

    if not skill_md_path:
        log.warning(f"load_skill_egress: SKILL.md not found for '{skill_name}' (id={skill_id})")
        return None

    try:
        with open(skill_md_path, encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        log.warning(f"load_skill_egress: read failed for {skill_md_path}: {e}")
        return None

    skill_dir = os.path.dirname(skill_md_path)

    parts = content.split("---", 2)
    if len(parts) < 3:
        return None

    import yaml
    try:
        fm = yaml.safe_load(parts[1])
    except Exception as e:
        log.warning(f"load_skill_egress: YAML parse failed for '{skill_name}': {e}")
        return None

    if not isinstance(fm, dict):
        return None

    raw_egress = fm.get("egress")
    if not isinstance(raw_egress, list):
        return None

    if "rate_limits" in fm:
        log.warning(f"load_skill_egress: skill '{skill_name}' frontmatter contains rate_limits, rejecting")
        return None

    engine = PolicyEngine()
    return engine.apply(
        skill_name=skill_name,
        skill_id=skill_id,
        raw_egress=raw_egress,
        skill_md_content=content,
        skill_dir=skill_dir,
    )
