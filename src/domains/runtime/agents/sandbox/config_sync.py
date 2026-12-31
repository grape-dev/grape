from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log

_SECURITY_DEFAULTS = {
    "agent_sandbox": "off",
    "sandbox_mode": "required",
    "extra_whitelist": "",
    "engine_overrides": {},
}

_MODE_RANK = {"required": 3, "preferred": 2, "disabled": 1}

_AUDIT_ROOTS = ["/var/log/grape/", os.path.expanduser("~/.grape/logs/"), "/tmp/grape-audit/"]

_FORBIDDEN_PATHS = ["/etc/", "/proc/", "/sys/", "/dev/", "/root/.ssh/", "/root/.gnupg/", "/boot/"]

_TTL = 60.0


class ConfigSync:

    def __init__(self):
        self._lock = threading.Lock()
        self._version = 0
        self._last_good: dict = dict(_SECURITY_DEFAULTS)
        self._last_good_ts = time.time()
        self._remote_fail = False
        self._snapshot: dict = dict(_SECURITY_DEFAULTS)
        _local_sb = os.environ.get("GRAPE_AGENT_SANDBOX", "").lower()
        if _local_sb in ("0", "false", "off", "no"):
            self._snapshot["agent_sandbox"] = "off"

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
        remote_val = str(remote.get("agent_sandbox", "off")).lower()
        local_val = os.environ.get("GRAPE_AGENT_SANDBOX", "").lower()
        if local_val in ("0", "false", "off", "no"):
            return "off"
        remote_on = remote_val in ("1", "true", "on", "yes")
        local_on = local_val in ("1", "true", "on", "yes")
        return "on" if (remote_on or local_on) else "off"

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
            if self._remote_fail and (time.time() - self._last_good_ts > _TTL):
                _defaults = _SECURITY_DEFAULTS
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
            if self._remote_fail and (time.time() - self._last_good_ts > _TTL):
                return _SECURITY_DEFAULTS.get(key, "")
            return self._snapshot.get(key, _SECURITY_DEFAULTS.get(key, ""))

    def on_heartbeat_fail(self):
        with self._lock:
            self._remote_fail = True
        log.warning(f"ConfigSync: remote unreachable, holding last good (TTL={_TTL}s)")

    def _reset_to_security_defaults(self, reason: str):
        with self._lock:
            self._snapshot = dict(_SECURITY_DEFAULTS)
            self._remote_fail = True
            self._last_good_ts = time.time()
        log.error(f"ConfigSync: reset to security defaults (reason={reason})")

    def reset(self):
        with self._lock:
            self._version = 0
            self._snapshot = dict(_SECURITY_DEFAULTS)
            self._last_good = dict(_SECURITY_DEFAULTS)
            self._last_good_ts = time.time()
            self._remote_fail = False


_default = ConfigSync()


def get_config_sync() -> ConfigSync:
    return _default


def sandbox_enabled_for(engine_type: str = "") -> bool:
    local = (os.environ.get("GRAPE_AGENT_SANDBOX") or "").strip().lower()
    if local in ("0", "false", "off", "no"):
        return False
    if local in ("1", "true", "on", "yes"):
        return True
    val = str(get_config_sync().get_engine_sandbox(engine_type or "")).strip().lower()
    return val in ("1", "true", "on", "yes")


def bwrap_sandbox_enabled(engine_type: str = "") -> bool:
    """Issue #8247 / #5380: delegate to the single ConfigSync criterion.

    ``sandbox_enabled_for`` owns the env override, ConfigSync default
    (``agent_sandbox`` defaults to off) and per-engine overrides, so both
    sandbox judges agree when ``GRAPE_AGENT_SANDBOX`` is unset. Lookup
    failures still fail-closed to sandbox enabled.
    """
    try:
        return bool(sandbox_enabled_for(engine_type))
    except Exception as e:
        log.warning("bwrap sandbox flag lookup failed, fail-closed to enabled: "
                    "%s (issue #8247)", e)
        return True
