# -*- coding: utf-8 -*-
"""CLI 能力探测共享 helper（PR #2272 F7 整改：#1190 已确立口径单源化）。

`<cli> acp --help` 型能力判别的公共骨架，由 aishell_dsh_capable 与
codearts_acp_capable 复用（此前两份各写一遍，codearts 侧缺缓存/告警/可调
超时，每轮 discover 重复拉起子进程且失败静默——QA PR #2272 F7）。

口径（继承 aishell_acp QA #1190 M1/I1/I2/I4 整改结论）：
- 超时默认 20s（同仓 Windows 冷启动实测口径，hermes.exe 冷启 8s+ 实证），
  env RUNTIME_ENGINE_CAP_TIMEOUT 可调（范围校验 + 非法值告警）；
- 结果按 cli_path 进程内缓存，TTL 同 RUNTIME_PROBE_INTERVAL（默认 600s）；
- 负面结论（exit≠0 / 无签名 / 异常）按 RUNTIME_PROBE_NEGATIVE_TTL
  （默认 6h）负缓存；超时仍按短 TTL 重试（可能是真冷启动）；
- 判 False 时 log.warning 一次（按 (cli_path, reason) 去重）；
- 解码显式 utf-8+replace、判定读 stdout+stderr，防中文 Windows 默认编码
  静默误判；stdin=DEVNULL 防交互式同名工具抢占父进程 stdin。

引擎差异只允许出现在 judge 回调（能力签名/封禁文案判据）与 engine_label，
不得另写超时/缓存/告警分支（B2 五源纪律：差异值须登记来源）。
"""
from __future__ import annotations

import logging
import subprocess
import time

log = logging.getLogger("devops-bot")


def _env_float(name: str, default: float) -> float:
    """env 数值解析：范围校验 + 非法值告警（QA #1230 I4——对齐
    routes/runtime.py:206 既有口径 1~86400：非法/越界不再静默回退默认，
    TTL<=0 等价关缓存会让发现层每轮重新拉起子进程，必须显式可见）。"""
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
    """跑一次带缓存/告警口径的 CLI 能力判别。

    - judge(returncode, output_lower, tail) -> (capable: bool, reason: str)：
      引擎各自的判据（reason 为 "" 时视为 capable=True）；
    - cache / warned 由调用方的公开函数持有（进程内、按函数隔离，
      形态 cli_path -> (monotonic_ts, capable, ttl_used)）。
    """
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
