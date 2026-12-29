from __future__ import annotations

import os
import re
import socket

from src.kernel.config import log

_SUBMODULE_ALLOWED_SCHEMES = ("https",)
_SUBMODULE_METADATA_HOSTS = ("metadata.google.internal", "metadata", "instance-data")
_SUBMODULE_MAX_DEPTH = 8
_SUBMODULE_REASON_MAX = 300
_SUBMODULE_GITMODULES = ".gitmodules"
_SUBMODULE_REJECTED = "gitmodules_rejected:"


class _SubmoduleValidationError(Exception):
    pass


def _ip_is_public(ip) -> bool:
    v4 = getattr(ip, "ipv4_mapped", None)
    if v4 is not None:
        ip = v4
    return bool(ip.is_global)


def _submodule_url_label(raw: str) -> str:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(raw or "")
    except ValueError:
        return "<malformed>"
    scheme = (parsed.scheme or "").lower()
    if not scheme:
        return "<relative>"
    try:
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
    except ValueError:
        return f"{scheme}://<invalid>"
    if not host:
        return f"{scheme}://"
    return f"{scheme}://{host}" + (f":{port}" if port else "")


def _validate_submodule_host(host: str, port: int) -> None:
    import ipaddress

    if (host in _SUBMODULE_METADATA_HOSTS or host == "localhost"
            or host.endswith((".local", ".internal", ".localhost"))):
        raise _SubmoduleValidationError(f"host not allowed: {host}")
    if "%" in host:
        raise _SubmoduleValidationError(f"host not allowed: {host}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not _ip_is_public(ip):
            raise _SubmoduleValidationError(f"non-public address rejected: {host}")
        return
    if "." not in host:
        raise _SubmoduleValidationError(f"host not fully qualified: {host}")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise _SubmoduleValidationError(
            f"host resolution failed: {host}") from e
    if not infos:
        raise _SubmoduleValidationError(f"host resolution failed: {host}")
    for info in infos:
        addr = (info[4] or [""])[0] if len(info) > 4 else ""
        try:
            resolved = ipaddress.ip_address(str(addr))
        except ValueError as e:
            raise _SubmoduleValidationError(
                f"host resolution invalid: {host}") from e
        if not _ip_is_public(resolved):
            raise _SubmoduleValidationError(
                f"host resolves to non-public address: {host}")


def _validate_submodule_url(url: str) -> None:
    from urllib.parse import urlsplit

    raw = url or ""
    if not raw.strip():
        raise _SubmoduleValidationError("missing url")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise _SubmoduleValidationError(
            f"url contains control characters: {_submodule_url_label(raw)}")
    if raw.lower().startswith("ext::"):
        raise _SubmoduleValidationError("url scheme not allowed: ext")
    try:
        parsed = urlsplit(raw)
    except ValueError as e:
        raise _SubmoduleValidationError(
            f"url malformed: {_submodule_url_label(raw)}") from e
    scheme = (parsed.scheme or "").lower()
    if scheme not in _SUBMODULE_ALLOWED_SCHEMES:
        raise _SubmoduleValidationError(
            f"url scheme not allowed: {scheme or '-'} ({_submodule_url_label(raw)})")
    if parsed.username or parsed.password:
        raise _SubmoduleValidationError("url userinfo not allowed")
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise _SubmoduleValidationError("url missing host")
    try:
        port = parsed.port
    except ValueError as e:
        raise _SubmoduleValidationError(
            f"url invalid port: {_submodule_url_label(raw)}") from e
    if port is not None and not (1 <= port <= 65535):
        raise _SubmoduleValidationError(
            f"url invalid port: {_submodule_url_label(raw)}")
    _validate_submodule_host(host, port or 443)


def _validate_submodule_path(work_dir: str, base_dir: str, rel: str) -> str:
    raw = rel or ""
    if not raw:
        raise _SubmoduleValidationError("missing path")
    if any(ord(ch) < 32 for ch in raw) or "\\" in raw:
        raise _SubmoduleValidationError(f"unsafe path: {raw[:80]}")
    if raw.startswith("/") or os.path.isabs(raw):
        raise _SubmoduleValidationError(f"absolute path rejected: {raw[:80]}")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _SubmoduleValidationError(f"unsafe path: {raw[:80]}")
    if any(part == ".git" for part in parts):
        raise _SubmoduleValidationError(f"unsafe path: {raw[:80]}")
    root_real = os.path.realpath(work_dir)
    cur = base_dir
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise _SubmoduleValidationError(f"symlink path rejected: {raw[:80]}")
    target_real = os.path.realpath(os.path.join(base_dir, raw))
    if target_real != root_real and not target_real.startswith(root_real + os.sep):
        raise _SubmoduleValidationError(f"path escapes worktree: {raw[:80]}")
    return target_real


def _read_gitmodules_entries(path: str, run_git, probe_timeout: int) -> dict:
    r = run_git(["config", "--file", path, "--no-includes", "--list", "-z"],
                timeout=probe_timeout)
    if r is None or r.returncode != 0:
        raise _SubmoduleValidationError(f".gitmodules parse failed: {path}")
    sections: dict = {}
    for rec in (r.stdout or "").split("\0"):
        if not rec:
            continue
        key, _, val = rec.partition("\n")
        m = re.match(r"^submodule\.(.+)\.(url|path)$", key, re.IGNORECASE)
        if not m:
            continue
        sections.setdefault(m.group(1), {})[m.group(2).lower()] = val.strip()
    return sections


def _scan_gitmodules_layer(root_real: str, gm_path: str, base_dir: str, depth: int,
                           seen: set, *, run_git, probe_timeout: int) -> tuple[list, list, int]:
    if os.path.islink(gm_path):
        parent = os.path.basename(os.path.dirname(gm_path)) or "."
        return [f"gitmodules is symlink: {parent}"], [], 0
    real_gm = os.path.realpath(gm_path)
    if real_gm in seen:
        return [], [], 0
    seen.add(real_gm)
    if depth > _SUBMODULE_MAX_DEPTH:
        return ["gitmodules nesting too deep"], [], 0
    try:
        sections = _read_gitmodules_entries(real_gm, run_git, probe_timeout)
    except _SubmoduleValidationError as e:
        return [str(e)], [], 0
    errors: list = []
    targets: list = []
    checked = 0
    for name, entry in sections.items():
        url = entry.get("url") or ""
        path = entry.get("path") or ""
        try:
            if not url:
                raise _SubmoduleValidationError("missing url")
            if not path:
                raise _SubmoduleValidationError("missing path")
            _validate_submodule_url(url)
            target = _validate_submodule_path(root_real, base_dir, path)
        except _SubmoduleValidationError as e:
            errors.append(f"submodule {name}: {e}")
            continue
        checked += 1
        targets.append((name, target))
    return errors, targets, checked


def init_workspace_submodules(work_dir: str, token: str = "",
                              repo_key: str = "", *, run_git,
                              probe_timeout: int, update_timeout: int) -> dict:
    out = {"ok": True, "reason": "", "checked": 0}
    root_real = os.path.realpath(work_dir)
    seen: set = set()
    queued: set = set()
    errors: list = []
    layer = [(root_real, 0)]
    while layer and not errors:
        next_layer: list = []
        for repo_dir, depth in layer:
            gm_path = os.path.join(repo_dir, _SUBMODULE_GITMODULES)
            layer_errors, targets, checked = _scan_gitmodules_layer(
                root_real, gm_path, repo_dir, depth, seen,
                run_git=run_git, probe_timeout=probe_timeout)
            out["checked"] += checked
            if layer_errors:
                errors.extend(layer_errors)
                break
            r = run_git(["-C", repo_dir, "submodule", "update", "--init"],
                        token=token, repo_key=repo_key, timeout=update_timeout,
                        harden=True)
            if r is None or r.returncode != 0:
                out["ok"] = False
                out["reason"] = ((((r.stderr if r is not None else "") or "")
                                  or "git exec failed")[:_SUBMODULE_REASON_MAX])
                return out
            for name, target in targets:
                nested = os.path.join(target, _SUBMODULE_GITMODULES)
                if os.path.islink(nested):
                    errors.append(f"submodule {name}: nested .gitmodules is symlink")
                elif os.path.isfile(nested) and target not in queued:
                    queued.add(target)
                    next_layer.append((target, depth + 1))
            if errors:
                break
        layer = next_layer
    if errors:
        reason = "; ".join(errors)[:_SUBMODULE_REASON_MAX]
        out.update(ok=False, reason=f"{_SUBMODULE_REJECTED} {reason}")
        log.warning(f"workspace.submodule_rejected work_dir={work_dir} "
                    f"reason={reason}")
    return out