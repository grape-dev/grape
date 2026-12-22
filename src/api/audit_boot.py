"""审计层启动开关（薄桥）：经 mgmt 适配层装载 kernel 审计内核。

`GRAPE_AUDIT_ENABLED` 默认开启；显式关闭时输出告警并校验保留期，
避免开关遗漏导致审计静默缺失。
"""
from __future__ import annotations

import os

from src.kernel.config import log


def audit_enabled() -> bool:
    raw = (os.environ.get("GRAPE_AUDIT_ENABLED") or "").strip().lower()
    if not raw:
        return True
    return raw in ("1", "true", "on", "yes")


def _validate_config() -> None:
    raw = (os.environ.get("GRAPE_AUDIT_RETENTION_DAYS") or "").strip()
    if not raw:
        return
    try:
        days = int(raw)
    except ValueError:
        log.warning(f"invalid GRAPE_AUDIT_RETENTION_DAYS={raw!r}; fallback to default 180")
        return
    if days < 1:
        log.warning(f"out-of-range GRAPE_AUDIT_RETENTION_DAYS={days}; fallback to default 180")


def _warn_if_disabled() -> None:
    raw = (os.environ.get("GRAPE_AUDIT_ENABLED") or "").strip().lower()
    if raw in ("0", "false", "off", "no"):
        log.warning("audit layer disabled by GRAPE_AUDIT_ENABLED=0; write audit rows are not produced")


def maybe_install_audit(app) -> None:
    _validate_config()
    if not audit_enabled():
        _warn_if_disabled()
        return
    if getattr(app, "_grape_audit_installed", False):
        return
    try:
        from src.domains.mgmt.audit.bridge import install

        store = install(app)
        log.info("audit layer installed" + (f": {store.stats()}" if store else " (already)"))
    except Exception as exc:  # noqa: BLE001 - 审计层失败不得挡住业务启动
        log.warning(f"audit layer disabled (install failed): {exc}")
