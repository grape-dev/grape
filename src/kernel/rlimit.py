"""fd soft 上限抬到 hard 的唯一实现（worker 启动链与 lifespan 共用，Issue #6868）。

master worker 的两条启动链（`deploy/systemd/grape-worker-server.service`、`install-grape-systemd.sh`
→ `grape@.service` → `grape-systemd-run.sh worker`）都没有 `LimitNOFILE`/`ulimit`，两条链最终都
exec `scripts/start-worker.py`；把约束落在这里，`LimitNOFILE` 才不必逐份 unit/drop-in 复制——复制
出的多份约束必然漂移，一处漏配即回到 soft=1024，accept 打穿后 2 秒内可刷出上千条 EMFILE。

只把 soft 抬到 hard，不提 hard（提 hard 需特权）。hard 低于 `min_expected` 时打 WARNING 并给出
人工 `LimitNOFILE` 修复指引：这类宿主只能由运维改单元或 sysctl，进程侧再抬高就是越权。

幂等、best-effort：launcher 已抬过时 lifespan 再调用是 no-op；任何失败只记录、不阻断启动。
Windows 无 `resource` 模块，返回 `unsupported`。
"""
from __future__ import annotations

from src.kernel.fd_probe import load_resource

DEFAULT_MIN_SOFT = 65536


def _parse_min_expected(min_expected):
    """目标 soft 下限：显式入参 > `GRAPE_NOFILE_MIN`（默认 65536）；非法/非正值回落默认。"""
    if min_expected is not None:
        try:
            value = int(min_expected)
        except (TypeError, ValueError):
            return DEFAULT_MIN_SOFT
        return value if value > 0 else DEFAULT_MIN_SOFT
    import os
    raw = (os.environ.get("GRAPE_NOFILE_MIN") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MIN_SOFT
    except ValueError:
        return DEFAULT_MIN_SOFT
    return value if value > 0 else DEFAULT_MIN_SOFT


def _limits(getrlimit_value):
    """把 `getrlimit` 返回值规范成 `(soft, hard)` 整数对；`unlimited`(-1) 原样保留。"""
    try:
        soft, hard = getrlimit_value
        return int(soft), int(hard)
    except (TypeError, ValueError):
        return None


def raise_nofile_to_hard(min_expected=None, getrlimit=None, setrlimit=None) -> dict:
    """把 RLIMIT_NOFILE 的 soft 抬到 hard，返回可记录/可断言的结果字典。

    结果字段：`status`（raised / already / unsupported / failed）、
    `before` / `after`（soft,hard 三元组，取不到为 None）、`hard`、`min_expected`。
    """
    resource = load_resource()
    if getrlimit is None:
        getrlimit = getattr(resource, "getrlimit", None) if resource else None
    if setrlimit is None:
        setrlimit = getattr(resource, "setrlimit", None) if resource else None
    target_min = _parse_min_expected(min_expected)
    result = {
        "status": "unsupported",
        "before": None,
        "after": None,
        "hard": None,
        "min_expected": target_min,
    }
    if resource is None or getrlimit is None or setrlimit is None:
        return result
    try:
        before = _limits(getrlimit(resource.RLIMIT_NOFILE))
    except Exception:
        result["status"] = "failed"
        return result
    if before is None:
        result["status"] = "failed"
        return result
    soft, hard = before
    result["before"] = before
    result["hard"] = hard
    result["after"] = before

    if soft == -1:
        result["status"] = "already"
    else:
        target_soft = hard if hard != -1 else max(soft, target_min)
        if target_soft > soft:
            try:
                setrlimit(resource.RLIMIT_NOFILE, (target_soft, hard))
            except Exception:
                result["status"] = "failed"
            else:
                result["status"] = "raised"
                result["after"] = _limits(getrlimit(resource.RLIMIT_NOFILE)) or (target_soft, hard)
        else:
            result["status"] = "already"

    if hard != -1 and hard < target_min:
        result["hard_below_expected"] = True
        _warn_hard_below_expected(result, hard, target_min)
    else:
        result["hard_below_expected"] = False
    _log_raised(result)
    return result


def _log_raised(result: dict) -> None:
    """启动链上的上限变化必须进日志：值班只看 `journalctl` 就能确认约束是否生效。"""
    try:
        from src.kernel.config import log
    except Exception:
        return
    before, after = result.get("before"), result.get("after")
    if result.get("status") == "raised" and before and after:
        log.info(f"[rlimit] nofile soft raised {before[0]} -> {after[0]} (hard={after[1]})")
    else:
        log.debug(f"[rlimit] nofile soft/hard={after} status={result.get('status')}")


def _warn_hard_below_expected(result: dict, hard: int, target_min: int) -> None:
    try:
        from src.kernel.config import log
    except Exception:
        return
    log.warning(
        f"[rlimit] nofile hard={hard} below expected {target_min}: 进程侧无法再抬高。"
        f"运维处置：systemd 单元加 LimitNOFILE={target_min}（或 sysctl fs.nr_open / "
        f"/etc/security/limits.conf）后重启 worker；soft 生效值见 /proc/<pid>/limits。"
    )


def nofile_summary(result: dict) -> str:
    """启动日志用的 `soft/hard` 文本；取不到时 `unknown`（不伪装成 0）。"""
    after = result.get("after")
    try:
        soft, hard = after
    except (TypeError, ValueError):
        return "unknown"
    return f"{soft}/{hard}"
