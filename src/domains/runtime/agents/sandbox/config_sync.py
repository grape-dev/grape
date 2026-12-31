from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log
from src.domains.runtime.engine.provider_check import resolve_runtime_type

_SECURITY_DEFAULTS_BASE = {
    "sandbox_mode": "required",
    "extra_whitelist": "",
    "engine_overrides": {},
}

_OFF_TOKENS = frozenset({"0", "false", "off", "no"})
_ON_TOKENS = frozenset({"1", "true", "on", "yes"})

_CLOUD_FORCE_WARNED: set[str] = set()
_CLOUD_FORCE_LOCK = threading.Lock()


def _warn_cloud_force(reason: str) -> None:
    with _CLOUD_FORCE_LOCK:
        if reason in _CLOUD_FORCE_WARNED:
            return
        _CLOUD_FORCE_WARNED.add(reason)
    log.warning(f"cloud worker forces agent_sandbox=on, ignoring {reason}")


def _is_cloud_worker_runtime() -> bool:
    env = {
        "GRAPE_RUNTIME_MODE": os.environ.get("GRAPE_RUNTIME_MODE", ""),
        "CLOUD_WORKER_PROVIDER": os.environ.get("CLOUD_WORKER_PROVIDER", ""),
    }
    return resolve_runtime_type(env=env) == "cloud"


def _default_agent_sandbox() -> str:
    """Cloud workers are always sandboxed; the main service defaults off."""
    return "on" if _is_cloud_worker_runtime() else "off"


def _agent_sandbox_override() -> str:
    raw = (os.environ.get("GRAPE_AGENT_SANDBOX") or "").strip().lower()
    if _is_cloud_worker_runtime():
        if raw in _OFF_TOKENS:
            _warn_cloud_force("explicit GRAPE_AGENT_SANDBOX=off")
        return "on"
    if raw in _OFF_TOKENS:
        return "off"
    if raw in _ON_TOKENS:
        return "on"
    return ""


def _security_defaults() -> dict:
    defaults = dict(_SECURITY_DEFAULTS_BASE)
    defaults["agent_sandbox"] = _agent_sandbox_override() or _default_agent_sandbox()
    return defaults

_MODE_RANK = {"required": 3, "preferred": 2, "disabled": 1}

_AUDIT_ROOTS = ["/var/log/grape/", os.path.expanduser("~/.grape/logs/"), "/tmp/grape-audit/"]

_FORBIDDEN_PATHS = ["/etc/", "/proc/", "/sys/", "/dev/", "/root/.ssh/", "/root/.gnupg/", "/boot/"]

_TTL = 60.0


class ConfigSync:

    def __init__(self):
        self._lock = threading.Lock()
        self._version = 0
        _defaults = _security_defaults()
        self._last_good: dict = dict(_defaults)
        self._last_good_ts = time.time()
        self._remote_fail = False
        self._snapshot: dict = dict(_defaults)

    def apply_remote(self, config: dict, version: int) -> bool:
        if not config or not isinstance(config, dict):
            return False

        if version > 0 and version < self._version:
            log.warning(f"ConfigSync: reject version rollback {version} < {self._version}")
            self._reset_to_security_defaults("version rollback")
            return False
        if version > 0 and version == self._version:
            return False

        try:
            new_snapshot = dict(self._snapshot)

            new_snapshot["agent_sandbox"] = self._merge_agent_sandbox(config)
            new_snapshot["sandbox_mode"] = self._merge_sandbox_mode(config)
            new_snapshot["extra_whitelist"] = self._merge_whitelist(config)
            new_snapshot["engine_overrides"] = self._merge_engine_overrides(config)

            audit_path = self._resolve_audit_path(
                config.get("audit_path", ""), "GRAPE_SANDBOX_AUDIT_PATH",
                "/var/log/grape/sandbox-audit.jsonl")
            new_snapshot["audit_path"] = audit_path

            ext_audit_path = self._resolve_audit_path(
                config.get("ext_audit_path", ""), "GRAPE_EXTERNAL_API_AUDIT_PATH",
                "/var/log/grape/external-api-audit.jsonl")
            new_snapshot["ext_audit_path"] = ext_audit_path

            with self._lock:
                self._snapshot = new_snapshot
                self._version = max(version, self._version + 1)
                self._last_good = dict(new_snapshot)
                self._last_good_ts = time.time()
                self._remote_fail = False

            log.info(f"ConfigSync: applied version={self._version}")
            return True

        except Exception as e:
            log.error(f"ConfigSync: apply failed (reset to security defaults): {e}")
            self._reset_to_security_defaults(str(e))
            return False

    def _merge_agent_sandbox(self, remote: dict) -> str:
        override = _agent_sandbox_override()
        if override:
            if override == "on" and _is_cloud_worker_runtime():
                remote_raw = remote.get("agent_sandbox")
                if remote_raw is not None and str(remote_raw).strip().lower() in _OFF_TOKENS:
                    _warn_cloud_force("remote agent_sandbox=off")
            return override
        remote_val = str(remote.get("agent_sandbox", "off")).lower()
        return "on" if remote_val in _ON_TOKENS else "off"

    def _merge_sandbox_mode(self, remote: dict) -> str:
        remote_val = str(remote.get("sandbox_mode", "preferred")).lower()
        local_val = os.environ.get("GRAPE_SANDBOX_MODE", "preferred").lower()
        remote_rank = _MODE_RANK.get(remote_val, 2)
        local_rank = _MODE_RANK.get(local_val, 2)
        if remote_rank >= local_rank:
            return remote_val if remote_val in _MODE_RANK else "preferred"
        return local_val if local_val in _MODE_RANK else "preferred"

    def _merge_whitelist(self, remote: dict) -> str:
        remote_wl = set(d.strip() for d in str(remote.get("extra_whitelist", "")).split(",") if d.strip())
        local_wl = set(d.strip() for d in os.environ.get("GRAPE_SANDBOX_EXTRA_WHITELIST", "").split(",") if d.strip())
        intersection = remote_wl & local_wl if remote_wl and local_wl else remote_wl
        return ",".join(sorted(intersection))

    def _resolve_audit_path(self, remote_path: str, env_key: str, default_path: str) -> str:
        path = remote_path or os.environ.get(env_key, "") or default_path

        path = os.path.normpath(path)

        if ".." in path:
            log.error(f"ConfigSync: audit path contains '..': {path}")
            return default_path

        for forbidden in _FORBIDDEN_PATHS:
            if path.startswith(forbidden):
                log.error(f"ConfigSync: audit path in forbidden dir: {path}")
                return default_path

        real = os.path.realpath(path)
        if real != path and os.path.exists(path):
            log.error(f"ConfigSync: audit path is symlink: {path} -> {real}")
            return default_path

        return path

    def _merge_engine_overrides(self, remote: dict) -> dict[str, str]:
        remote_overrides = remote.get("engine_overrides", {})
        if not isinstance(remote_overrides, dict):
            return {}
        return {k: v.lower() for k, v in remote_overrides.items()}

    def get_engine_sandbox(self, engine_type: str) -> str:
        with self._lock:
            override = _agent_sandbox_override()
            if override:
                return override
            if self._remote_fail and (time.time() - self._last_good_ts > _TTL):
                _defaults = _security_defaults()
                overrides = _defaults.get("engine_overrides", {})
                if engine_type in overrides:
                    return overrides[engine_type]
                return _defaults.get("agent_sandbox", "off")

            overrides = self._snapshot.get("engine_overrides", {})
            if engine_type in overrides:
                return overrides[engine_type]
            return self._snapshot.get("agent_sandbox", "off")

    def get(self, key: str) -> str:
        with self._lock:
            if key == "agent_sandbox":
                override = _agent_sandbox_override()
                if override:
                    return override
            if self._remote_fail and (time.time() - self._last_good_ts > _TTL):
                return _security_defaults().get(key, "")
            return self._snapshot.get(key, _security_defaults().get(key, ""))

    def on_heartbeat_fail(self):
        with self._lock:
            self._remote_fail = True
        log.warning(f"ConfigSync: remote unreachable, holding last good (TTL={_TTL}s)")

    def _reset_to_security_defaults(self, reason: str):
        with self._lock:
            self._snapshot = _security_defaults()
            self._remote_fail = True
            self._last_good_ts = time.time()
        log.error(f"ConfigSync: reset to security defaults (reason={reason})")

    def reset(self):
        with self._lock:
            _defaults = _security_defaults()
            self._version = 0
            self._snapshot = dict(_defaults)
            self._last_good = dict(_defaults)
            self._last_good_ts = time.time()
            self._remote_fail = False


_default = ConfigSync()


def get_config_sync() -> ConfigSync:
    return _default


def sandbox_enabled_for(engine_type: str = "") -> bool:
    override = _agent_sandbox_override()
    if override:
        return override == "on"
    val = str(get_config_sync().get_engine_sandbox(engine_type or "")).strip().lower()
    return val in _ON_TOKENS


def bwrap_sandbox_enabled(engine_type: str = "") -> bool:
    """Issue #8247 / #5380: delegate to the single ConfigSync criterion.

    ``sandbox_enabled_for`` owns the env override, ConfigSync default
    (``agent_sandbox`` defaults to off on the main service, cloud workers
    are always on) and per-engine overrides, so both
    sandbox judges agree when ``GRAPE_AGENT_SANDBOX`` is unset. Lookup
    failures still fail-closed to sandbox enabled.
    """
    try:
        return bool(sandbox_enabled_for(engine_type))
    except Exception as e:
        log.warning("bwrap sandbox flag lookup failed, fail-closed to enabled: "
                    "%s (issue #8247)", e)
        return True
