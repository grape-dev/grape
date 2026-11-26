"""本机直连引擎真实健康探测（方案 C，local-direct-health-probe-design.md）。

远端 worker 已在其主机跑 `--version` 探测本机 CLI；本机直连引擎同样可探测，
统一走此模块：线程池 + 单引擎超时 + 总时长限制，不阻塞事件循环。
"""
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as _CFTimeout

from src.kernel.config import log

LOCAL_PROBE_TIMEOUT = 5          # 单引擎 --version 超时（秒），与 worker 现有实现（agent.py:46）一致
# 全量探测总上限（秒）。Issue #2545：25 → 35——hermes 探活由两段扩为三段
# （--version 5s + ACP 握手预算 + 最小模型调用 5s），原 25s 预算下最坏情形
# 会撞总闸被误标 healthy=False（Spec 验收：不误判）。
LOCAL_PROBE_MAX_TOTAL = 35
MODEL_CALL_TIMEOUT = 5           # hermes 最小模型调用超时（秒，Issue #2545）——沿用单引擎超时预算

# ===== Issue #4219：探活失败分级 =====
# 现场（2026-11-24 ecs-grape-master-002）：hermes 一次最小模型调用抖动 → healthy=0 →
# upsert 无条件覆写 → 认领闸门整轮（10 分钟）拒绝 → 同一 WARNING 刷 2,353 条。
# 单次瞬时失败不该等价于「执行器不可用」，因此把失败分成两类：
#   硬失败（结构性）—— 未安装 / `--version` 非 0 / CLI 起不来或挂死（spawn）/
#                       模型不存在（404，配置错配，靠抖动自愈不了）；
#                        首轮即 healthy=0（保留 #1982/#9491「零输出挂死」保护）。
#   软失败（瞬时抖动）—— ACP 握手失败 / 总预算超时 / 未分类异常；
#                        连续 RUNTIME_PROBE_FAIL_TRIP 次（默认 2，与远端心跳
#                        `probe_fail_count+1>=2` 同尺）才降级 → probe_status='degraded'。
# 未在 PROBE_HARD_CLASSES 内的失败类别一律按软失败处理（见 probe_fail_is_hard）。
PROBE_HARD_CLASSES = frozenset({"not_installed", "version", "spawn", "model_not_found"})


def probe_fail_is_hard(fail_class: str) -> bool:
    """失败类别 → 是否结构性不可用（未知类别按软失败处理，宁可多等一轮）。"""
    return (fail_class or "").strip().lower() in PROBE_HARD_CLASSES


def _hermes_model_call_probe(timeout: float = MODEL_CALL_TIMEOUT) -> tuple[bool, dict]:
    """hermes 最小模型调用探针（Issue #2545）。

    ACP 握手只能证明引擎可起，暴露不了「模型名不在该 key 所属网关可用列表」——
    该错配此前 healthy 但实际 chat 404 Model not found。此处在握手通过后补一次
    真实 1-token 补全（engine_model.minimal_model_call，统一模型名来源）：
      404/模型不存在 → (False, {"model_call": "model_not_found: <模型名>"}) → 探针置 unhealthy
      其余（200/其它状态/网络不可达/无配置）→ (True, detail) 不误判。
    任何异常都不让探针崩（单引擎失败不影响其他引擎）。
    """
    from src.domains.runtime.engine import engine_model
    try:
        cfg = engine_model.read_hermes_model_config()
        if not cfg:
            return True, {}
        return engine_model.minimal_model_call(cfg, timeout=timeout)
    except Exception as e:
        return True, {"model_call": "skipped: probe error (%s)" % e}


def _opencode_model_call_probe(timeout: float = MODEL_CALL_TIMEOUT) -> tuple[bool, dict, str]:
    """opencode 最小模型调用探针（Issue #3820）。

    opencode 的 `--version` 能证明 CLI 可起，但暴露不了「配置模型名不在该 key 所属
    网关可用列表」——该类错配此前要等任务真实调用才报 `Not Found: Model not found`。
    此处补一次 1-token 补全（engine_model.probe_engine_model_call，与启动/注册校验
    共用同一函数）：404 模型不存在 → (False, detail, 差异文案) → 探针置 unhealthy
    并在运行时页 probe_error 展示；其余（200/网络不可达/无配置）→ 不误判。
    """
    from src.domains.runtime.engine import engine_model
    try:
        return engine_model.probe_engine_model_call("opencode", timeout=timeout)
    except Exception as e:
        return True, {"model_call": "skipped: probe error (%s)" % e}, ""


def _probe_fail(eng: dict, fail_class: str, *, version: str = "", latency_ms: int = 0,
                detail: dict | None = None, error: str = "") -> dict:
    """构造一条探活失败结果（Issue #4219 分级）。

    probe_status：硬失败 = `failed`（首轮即摘除）、软失败 = `degraded`（可认领但降权，
    upsert 侧按连续次数决定何时翻成 `failed`）。同一条结果里带 `probe_fail_class`
    与 `hard`，供落了库的 runtime 行与日志取证使用。
    """
    hard = probe_fail_is_hard(fail_class)
    out = {**eng, "version": version, "healthy": False,
           "probe_status": "failed" if hard else "degraded",
           "probe_latency": int(latency_ms or 0),
           "probe_fail_class": fail_class, "hard": hard}
    if detail:
        out["probe_detail"] = detail
    if error:
        out["probe_error"] = error
    out.pop("probe_args", None)
    return out


def _probe_one(eng: dict) -> dict:
    """探测单个引擎：浅探参数来自 descriptor light_probe_args（默认 [--version]，
    hermes 覆盖 [acp, --check]——--version 探不出 ACP 依赖缺失，见
    hermes-acp-auto-bootstrap-design.md；B5 合一后散点收进 descriptor，
    本函数不再感知引擎名）。healthy=returncode==0。

    Issue #4219：失败出口统一走 `_probe_fail`，逐段标注失败类别——
    `not_installed` / `version` / `spawn`（含挂死超时）/ `acp` / `model_not_found` /
    `exception`，硬软语义见模块头注释。
    """
    cli = eng.get("cli_path") or ""
    if not cli or not eng.get("installed"):
        return _probe_fail(eng, "not_installed")
    _t0 = time.monotonic()
    _probe_detail = {}   # Issue #2545：模型调用探针详情（ACP 分支填充，全路径可见）
    _probe_error = ""    # Issue #3820：模型配置错误原因（运行时页 probe_error 展示）
    # B5 合一：浅探参数来自 descriptor light_probe_args（probe_args 覆盖保留）
    args = eng.get("probe_args")
    if not args:
        from src.domains.runtime.engine.descriptor import get_registry
        args = get_registry().light_probe_args(eng.get("name"))
    try:
        res = subprocess.run([cli] + args, capture_output=True, text=True, timeout=LOCAL_PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        # Issue #4219：CLI 起得来但不应答（挂死）属结构性失败——保留 #9491 的
        # 「零输出挂死」保护，零窗口降级。
        return _probe_fail(eng, "spawn", latency_ms=int((time.monotonic() - _t0) * 1000),
                           error=f"probe timeout ({LOCAL_PROBE_TIMEOUT}s)")
    except Exception as e:  # spawn 失败（CLI 被删/权限/EMFILE 等）
        return _probe_fail(eng, "spawn", latency_ms=int((time.monotonic() - _t0) * 1000),
                           error=f"probe spawn failed: {e}")
    latency_ms = int((time.monotonic() - _t0) * 1000)
    healthy = res.returncode == 0
    version = (res.stdout or "").strip().split("\n")[0][:60] if healthy else ""
    if not healthy:
        return _probe_fail(eng, "version", latency_ms=latency_ms,
                           error=(res.stderr or "").strip()[:200])
    if eng.get("acp_probe"):
        from src.domains.runtime.engine.acp_bootstrap import _acp_check
        # Issue #1982 R1：握手等待显式传剩余预算（≤LOCAL_PROBE_TIMEOUT 单引擎口径），
        # 不落 ACP_CHECK_TIMEOUT 默认 20s（服务端心跳口径，超出本机直连单引擎预算）。
        _budget = round(max(1.0, LOCAL_PROBE_TIMEOUT - (time.monotonic() - _t0)), 2)
        try:
            healthy = _acp_check(cli, timeout=_budget)
        except Exception as e:
            healthy = False
            _probe_error = f"acp handshake error: {e}"
        if not healthy:
            # Issue #4219：握手失败 = 软失败（依赖探测/临时起不来，下一轮可能自愈）
            return _probe_fail(eng, "acp", version=version, latency_ms=latency_ms,
                               error=_probe_error)
        # Issue #2545：握手通过后再做一次最小模型调用——模型名 vs 网关 key
        # 可用列表不对齐 → healthy=False + probe_detail 带 model_not_found 原因
        # （而非 healthy 但实际 chat 404 Model not found）。
        healthy, _probe_detail = _hermes_model_call_probe()
        if not healthy:
            # Issue #4219：模型名错配是配置错误，抖动自愈不了 → 硬失败
            return _probe_fail(eng, "model_not_found", version=version,
                               latency_ms=latency_ms, detail=_probe_detail)
    # Issue #3820：opencode `--version` 通过后补一次最小模型调用——配置模型名不在
    # 网关可用列表 → healthy=False + probe_error（运行时页提前暴露，不必等任务 404）
    if healthy and (eng.get("name") or "").lower().startswith("opencode"):
        healthy, _oc_detail, _probe_error = _opencode_model_call_probe()
        _probe_detail.update(_oc_detail)
        if not healthy:
            return _probe_fail(eng, "model_not_found", version=version,
                               latency_ms=latency_ms, detail=_probe_detail,
                               error=_probe_error)
    # probe_status 必须随结果一起返回：upsert 侧只认这几个字段，
    # 缺了它 agent_runtimes.probe_status 就永远停在 pending，
    # 健康判定把"从未探测"当成"低分/连败"，claim 直接被拒（2026-11-15 实证）。
    out = {**eng, "version": version, "healthy": healthy,
           "probe_status": "ok" if healthy else "failed",
           "probe_latency": latency_ms,
           "probe_fail_class": "", "hard": False}
    if _probe_detail:
        out["probe_detail"] = _probe_detail
    if _probe_error:
        out["probe_error"] = _probe_error
    out.pop("probe_args", None)
    return out


def probe_local_engines(engines: list | None = None) -> list[dict]:
    """探测本机已安装引擎，返回 [{name, version, healthy, cli_path, installed, ...}]。

    engines 缺省 = `discover_backends()`（含 cli_path/installed）。
    浅探参数由 _probe_one 按 descriptor light_probe_args 取（hermes 自动
    [acp, --check]：ACP 依赖缺失 → healthy=False，与 worker 注册口径一致，
    见 hermes-acp-auto-bootstrap-design.md）。probe.local_acp_deep_check=true
    的引擎浅探通过后追加深检（真实 ACP 握手 + 模型调用探针，见 _probe_one）。
    线程池并发 + 单引擎 5s 超时 + 总时长 ≤ LOCAL_PROBE_MAX_TOTAL（超时未完成引擎置 healthy=False）。
    """
    if engines is None:
        from src.domains.runtime.engine.executor import discover_backends
        engines = discover_backends()
    # [F1 恢复·PR #2047 复审] 本机探活深检位注入：probe.local_acp_deep_check=true 的引擎
    # （hermes——浅探 [acp, --check] 只验 ACP 依赖存在，深检才做真实握手 + 模型调用
    # 探针，Issue #1982 R1 / #2545：否则「healthy 但任务 404 Model not found」回归）。
    # 判定 = descriptor 位，不做引擎名分支（与 B5 收编口径一致）。
    from src.domains.runtime.engine.descriptor import get_registry as _reg
    engines = [
        {**e, "acp_probe": True}
        if e.get("installed") and _reg().probe_local_acp_deep_check(e.get("name"))
        else e
        for e in engines
    ]
    if not engines:
        return []
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(len(engines), 8)) as ex:
        pending = {ex.submit(_probe_one, e): e for e in engines}
        try:
            for fut in as_completed(pending, timeout=LOCAL_PROBE_MAX_TOTAL):
                try:
                    results.append(fut.result())
                except Exception:
                    # Issue #4219：探测线程内异常 → 软失败（未分类异常），不是结构性不可用
                    results.append(_probe_fail(pending[fut], "exception"))
        except _CFTimeout:
            # Issue #4219：撞总预算 ≠ 单引擎判定失败——标 budget_timeout（软失败），
            # 下一轮探活自愈；probe_error 保留预算文案供取证。
            for fut, eng in pending.items():
                if not fut.done():
                    results.append(_probe_fail(
                        eng, "budget_timeout",
                        error=f"probe budget exceeded ({LOCAL_PROBE_MAX_TOTAL}s)"))
    return results
