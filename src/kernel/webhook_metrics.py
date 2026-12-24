"""webhook 投递/拒绝指标（Issue #3906）：可安装收集器 + 无副作用 record。

背景（Loki 实测，1h）：`grape-event` 的 `Webhook rejected: token mismatch` 共 159 条，
其中 grape-dev/grape 148 条 —— 该仓同窗口投递 353 次，即 ~42% 投递被 403。现象只存在于
日志里：拒绝没有指标、没有告警，运维只能手工翻 Loki 才知道「有个仓一直被拒」。

本模块把「投递总数」与「拒绝数（按 provider/reason）」变成指标，比率告警
（`GrapeWebhookRejectRatioHigh`）的分母才有精确口径：

- `grape_webhook_deliveries_total{provider}`：到达验签环节、且已解析出仓库的投递数；
- `grape_webhook_rejected_total{provider,reason}`：被拒数。

分层约束（与 `src/kernel/comment_metrics.py` / `startup_metrics.py` 同口径）：
- kernel 不 import domains（check-arch R1 HARD），`CollectorRegistry` 由 insight 域持有；
- 这里只定义「可安装收集器 + record 入口」，由
  `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`；
- 未安装（worker 包不带 prometheus_client / 未启用 METRICS_ADDR）时 record 是 no-op，绝不抛；
- 一个进程可注册进多个 registry（各自 new 一个的测试也算），record 对所有已注册收集器同步计数。

label 限枚举（控制基数）：provider ≈ 平台卡数量；reason 见 `REJECT_REASONS`，仓库名**不进**
label（否则单仓基数随仓库数线性膨胀），repo 只在日志里。
"""
from __future__ import annotations

import logging
import threading
from typing import Any

_log = logging.getLogger(__name__)

# 拒绝原因枚举：与 webhook 路由的三个验签入口一一对应
#   token_mismatch      —— 带了 token/签名但与 managed_repos 的预期值不一致（陈旧 hook 的主形态）
#   signature_mismatch  —— HMAC 签名不匹配（github/gitlab/gitee 方言）
#   missing_credentials —— 请求根本没带 token/签名（平台侧未配置 Secret）
#   unmanaged           —— 仓库未托管（幽灵 webhook / 已解除托管）
#   other               —— 契约外分支，只计数不细分，避免基数膨胀
REJECT_REASONS = ("token_mismatch", "signature_mismatch", "missing_credentials",
                  "unmanaged", "other")

DELIVERIES_METRIC = "grape_webhook_deliveries_total"
REJECTED_METRIC = "grape_webhook_rejected_total"
ALIGNMENT_METRIC = "grape_webhook_alignment_total"

_LOCK = threading.Lock()
# [{"registry", "deliveries", "rejected"}]
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    """把 webhook 投递/拒绝计数器注册进给定 CollectorRegistry（按 registry 幂等）。

    返回 True 表示本次完成注册；同一 registry 二次调用返回 False（不重复建收集器）。
    依赖缺失（未装 prometheus_client → ImportError）或重名（ValueError）只降级为 no-op，
    绝不让 import 本模块的进程在启动期抛异常（本模块 docstring 的承诺）。
    """
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "alignment": Counter(
                    ALIGNMENT_METRIC,
                    "Webhook secret alignment/reconcile outcomes, by provider and outcome.",
                    ["provider", "outcome"],
                    registry=registry,
                ),
                "deliveries": Counter(
                    DELIVERIES_METRIC,
                    "Webhook deliveries that reached verification with a parsed repository.",
                    ["provider"],
                    registry=registry,
                ),
                "rejected": Counter(
                    REJECTED_METRIC,
                    "Webhook deliveries rejected by the platform (enum reason), by provider.",
                    ["provider", "reason"],
                    registry=registry,
                ),
            }
        except (ImportError, ValueError):
            # ImportError：进程不带 prometheus_client（worker 包 / 精简镜像）；
            # ValueError：同一 registry 重复注册。两者都只降级为 no-op。
            return False
        _INSTALLS.append(_inst)
        return True


def reset_installs() -> None:
    """测试用：清空已注册收集器（生产不调用）。"""
    with _LOCK:
        _INSTALLS.clear()


def _norm_provider(provider) -> str:
    """provider 归一（label 限枚举形态）：空值与异常形态折到 ``other``。"""
    p = str(provider or "").strip().lower()
    if not p or len(p) > 32 or not p.isascii():
        return "other"
    return p


def _norm_reason(reason) -> str:
    r = str(reason or "").strip().lower()
    return r if r in REJECT_REASONS else "other"


def record_delivery(provider) -> None:
    """记录一次到达验签环节的投递（未安装指标或计数异常时为 no-op）。"""
    p = _norm_provider(provider)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["deliveries"].labels(provider=p).inc()
        except Exception:  # pragma: no cover - 指标绝不影响投递
            pass


def record_reject(provider, reason) -> None:
    """记录一次被拒投递（reason 折到枚举，未安装时为 no-op）。"""
    p = _norm_provider(provider)
    r = _norm_reason(reason)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["rejected"].labels(provider=p, reason=r).inc()
        except Exception:  # pragma: no cover
            pass


#: 对齐/对账结果枚举（label 限枚举形态，未知值折到 other）。
#: 终态（需管理员授权 / 仓库迁移 / 仓库删除 / 凭据被拒）单独成 label：本单的核心
#: 就是「落终态、不再重试」，折进 other 后面板上分不出停在哪一步。
ALIGNMENT_OUTCOMES = ("aligned", "pending", "rebuilt", "cleared", "failed", "cooled",
                      "admin_required", "repo_moved", "repo_deleted", "credential_denied",
                      # Issue #7632 架构守护 A13：失败对账的三态必须各自成 label，
                      # 否则 `outcome="other"` 只能看到「对账发生过」，分不出复用/确认无/查询失败。
                      "reconcile_reused", "reconcile_missing", "reconcile_unknown")


def record_alignment(provider, outcome) -> None:
    """记录一次存量对齐/对账结果（Issue #5374 A13：任务不能只有日志）。

    与投递/拒绝计数同源（`install(registry)` 一次注册三项），未安装时 no-op。
    """
    p = _norm_provider(provider)
    o = str(outcome or "").strip().lower()
    if o not in ALIGNMENT_OUTCOMES:
        o = "other"
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["alignment"].labels(provider=p, outcome=o).inc()
        except Exception as e:  # noqa: BLE001 - 指标绝不影响任务，但缺失必须可定位
            # CS3-01：此前裸 pass，`alignment` 未注册时 KeyError 被吞、指标恒缺且无痕迹
            # （本单真实踩过这个形状）。降级为 debug，不阻断调度。
            _log.debug(f"webhook_metrics: alignment counter missing "
                       f"(provider={p}, outcome={o}): {e}")
