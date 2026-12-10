# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
import subprocess
import time

log = logging.getLogger("devops-bot")


def _env_float(name: str, default: float) -> float:
    import os
    raw = os.environ.get(name, "")
    try:
        v = float(raw) if raw else default
    except ValueError:
        log.warning(f"capability probe: env {name}={raw!r} not numeric, "
                    f"falling back to default {default}")
        return default
    if not (1.0 <= v <= 86400.0):
        log.warning(f"capability probe: env {name}={raw!r} out of range "
                    f"[1, 86400], falling back to default {default}")
        return default
    return v


def run_capability_probe(
    cli_path: str,
    args: list[str],
    judge,
    engine_label: str,
    cache: dict,
    warned: set,
    default_timeout: float = 20.0,
) -> bool:
    if not cli_path:
        return False
    timeout = _env_float("RUNTIME_ENGINE_CAP_TIMEOUT", default_timeout)
    ttl = _env_float("RUNTIME_PROBE_INTERVAL", 600.0)
    neg_ttl = _env_float("RUNTIME_PROBE_NEGATIVE_TTL", 21600.0)

    now = time.monotonic()
    hit = cache.get(cli_path)
    if hit and now - hit[0] < hit[2]:
        return hit[1]

    capable = False
    reason = "unknown"
    try:
        r = subprocess.run([cli_path] + list(args), capture_output=True,
                           text=True, stdin=subprocess.DEVNULL,
                           encoding="utf-8", errors="replace", timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).lower()
        # 失败原因必须带上 CLI 自己的输出尾部：「exit=1」对使用者毫无信息量，
        # 真正的病因（ERR_PNPM_EPERM / preinstall guard failed）就在最后几行。
        tail = " | ".join(
            ln.strip() for ln in ((r.stderr or r.stdout or "").strip().splitlines()[-6:])
            if ln.strip())[:400]
        capable, reason = judge(r.returncode, out, tail)
    except subprocess.TimeoutExpired:
        reason = f"timeout after {timeout}s"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"

    ttl_used = ttl if (capable or reason.startswith("timeout")) else neg_ttl
    cache[cli_path] = (now, capable, ttl_used)
    if not capable:
        key = (cli_path, reason)
        if key not in warned:
            warned.add(key)
            log.warning(
                "%s capability probe failed: %s (%s) — engine will report "
                "installed=False; this negative result is cached for %.0fs "
                "(RUNTIME_PROBE_NEGATIVE_TTL)",
                engine_label, cli_path, reason, ttl_used)
    return capable
