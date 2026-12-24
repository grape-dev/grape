"""内测申请邮箱链路的业务计数器（Issue #4481，架构闸 A13）。

背景：本特性新增「发码 → 校验 → 留痕 → OAuth 建号/登录同步」链路，其判定结果
（同步成功 / 冲突 / 待定）与发码故障（限流 / 发信失败 / 落库失败）此前只落日志。
所有权闸是账号安全敏感判定，冲突率与发码故障率是「这道闸是否误伤真实用户」的
直接运维信号，只能 grep 日志就等于不可观测（同 Issue #4219 的教训：10 分钟
2,353 条 WARNING、控制台与巡检都看不见）。

本模块提供三个计数器（收集器定义在 kernel：kernel 不依赖 domains，由 insight 域
registry 调 ``install(registry)`` 注入，口径与 ``src/kernel/claim_metrics.py`` /
``src/kernel/comment_metrics.py`` 一致）：

    grape_beta_apply_send_code_total{result}        Counter  申请页发码结果
    grape_beta_apply_send_code_failure_total{reason} Counter 申请页发码失败原因（Issue #7042）
    grape_beta_apply_submit_total{result}           Counter  申请提交结果（含转发失败）
    grape_beta_apply_sync_total{action,reason}      Counter  建号/登录后的申请邮箱同步结果

标签基数有界：``result`` 与 ``action``/``reason`` 都取自固定枚举（见下方常量与
``auth/beta_apply_email.py`` 的 ``STATUS_*``/``REASON_*`` 常量）。

install 前全部 no-op（worker 包不带 prometheus_client 也能 import）。
"""
from __future__ import annotations

from typing import Any

# ===== 结果枚举（只用于口径说明与测试断言，调用方传字符串即可）=====

SEND_CODE_RESULTS = (
    "ok",                     # 验证码已发出
    "email_not_configured",   # 未配系统邮箱，申请可直接提交
    "email_invalid",          # 邮箱格式不合法
    "rate_limited",           # 验码服务限流（429）
    "send_failed",            # 发信失败（502）
    "store_failed",           # 验证码落库失败（503）
    "crypto_unavailable",     # 未配置加密密钥，申请邮箱无法密文落库（503）
    "failed",                 # 其它失败
)

SUBMIT_RESULTS = (
    "ok",                     # 已转发 Admin Console（含未配邮箱时直接提交）
    "reason_required",        # 申请理由为空（Issue #4961，400 且不转发）
    "username_not_found",     # 平台账号不存在（Issue #5297，400 且不转发/不留痕）
    "code_invalid",           # 验证码不正确/为空
    "rate_limited",           # 提交频率闸
    "verify_invalid",         # 核验凭据无效/过期/重放/失配（Issue #6300，400 不转发不烧码）
    "crypto_unavailable",     # 服务端加密密钥缺失（Issue #6300，503 CRYPTO_UNAVAILABLE，基础设施故障非配置缺失）
    "forward_failed",         # 转发失败或上游业务拒绝（不烧码、不留痕）
    "not_configured",         # Admin Console 未配置
    "failed",
)

SYNC_ACTIONS = (
    "synced",     # 已写入账号安全邮箱
    "conflict",   # 不覆盖（已有真实邮箱 / 被占用 / 平台邮箱不一致）
    "pending",    # 保持待定（平台未回传邮箱）
    "noop",       # 无记录 / 已消费 / 幂等
    "failed",     # 异常
)

CHECK_RESULTS = (
    "found",          # 平台账号存在
    "not_found",      # 平台明确不存在（404/410）
    "unknown",        # 无端点 / 超时 / 上游 5xx / 429 → fail-open
    "rate_limited",   # 探测频率闸拦截（本端点 429）
    "invalid",        # 参数缺失（accountType/accountName 为空）
)

# Issue #6300：归属核验凭据的签发/验签结果（A 档链路观测）。
VERIFY_RESULTS = (
    "issued",         # OAuth verify 回调签发成功
    "invalid",        # 提交携带的凭据验签失败（签名/格式/版本）
    "expired",        # 凭据过 TTL
    "reused",         # 凭据重放（单次性命中）
    "mismatch",       # 凭据与提交的渠道/账号名不一致
    "accepted",       # 验签+核对全通过
    "crypto_unavailable",  # 服务端加密密钥缺失（基础设施故障，非凭据本身问题）
    "present",         # 提交未携带凭据（未核验路径，仍放行）
)

#: 发码失败原因（与 ``auth/verification.SEND_FAILURE_REASONS`` 同词表，标签基数有界）。
SEND_CODE_FAILURE_REASONS = (
    "rate_limited",         # 限流（429）
    "store_unavailable",    # 验证码落库失败
    "upstream_unavailable", # 邮件下游失败
    "circuit_open",         # 熔断打开，未调用下游
    "inflight_saturated",   # 并发闸满，未调用下游
)

# ===== 收集器（install 前为 None，调用点全部 no-op）=====

_SEND_CODE: Any = None
_SEND_CODE_FAILURE: Any = None
_SUBMIT: Any = None
_SYNC: Any = None
_CHECK: Any = None
_VERIFY: Any = None
_INSTALL_REGISTRY: Any = None


def install(registry: Any) -> None:
    """把内测申请计数器注册到 prometheus_client CollectorRegistry（按 registry 幂等）。

    同一 registry 二次调用捕获 ``ValueError`` 直接返回（保留已绑定的收集器）；
    换一个 registry（测试里常见）则重新绑定，避免旧 registry 的计数继续被读到
    （与 ``claim_metrics.install`` 同口径）。
    """
    global _SEND_CODE, _SEND_CODE_FAILURE, _SUBMIT, _SYNC, _CHECK, _VERIFY, _INSTALL_REGISTRY
    from prometheus_client import Counter

    if _INSTALL_REGISTRY is registry and _SEND_CODE is not None:
        return
    try:
        _new_send_code = Counter(
            "grape_beta_apply_send_code_total",
            "Beta apply e-mail verification code requests by result (Issue #4481).",
            ["result"],
            registry=registry,
        )
        # Issue #7042：``result`` 只回答「成功/失败」，故障期看不出是下游发信、落库
        # 还是熔断——排障要靠原因维度，且原因取自封闭词表，标签基数有界。
        _new_send_code_failure = Counter(
            "grape_beta_apply_send_code_failure_total",
            "Beta apply e-mail verification code failures by reason (Issue #7042).",
            ["reason"],
            registry=registry,
        )
        _new_submit = Counter(
            "grape_beta_apply_submit_total",
            "Beta apply submissions by result (Issue #4481).",
            ["result"],
            registry=registry,
        )
        _new_sync = Counter(
            "grape_beta_apply_sync_total",
            "Beta apply e-mail synchronisation after signup/login (Issue #4481).",
            ["action", "reason"],
            registry=registry,
        )
        # A13（PR #2840 审查）：匿名存在性探测是账号安全敏感判定的输入闸，
        # 命中率直接决定「这道闸是否误伤真实用户」，只落日志同样等于不可观测。
        _new_check = Counter(
            "grape_beta_apply_check_total",
            "Beta apply account existence checks by result (Issue #5297).",
            ["result"],
            registry=registry,
        )
        # Issue #6300 A 档：归属核验凭据签发/验签结果——已核验/未核验占比与
        # 重放/失配率是这道闸的核心运维信号。
        _new_verify = Counter(
            "grape_beta_apply_verify_total",
            "Beta apply ownership verify credential results (Issue #6300).",
            ["result"],
            registry=registry,
        )
    except ValueError:  # pragma: no cover - 同一 registry 重复注册（幂等）
        return
    _SEND_CODE = _new_send_code
    _SEND_CODE_FAILURE = _new_send_code_failure
    _SUBMIT = _new_submit
    _SYNC = _new_sync
    _CHECK = _new_check
    _VERIFY = _new_verify
    _INSTALL_REGISTRY = registry


def _inc(metric: Any, **labels: str) -> None:
    if metric is None:
        return
    try:
        metric.labels(**labels).inc()
    except Exception:  # noqa: BLE001 - 指标失败绝不影响业务链路
        return


def record_send_code(result: str) -> None:
    """记一次申请页发码结果（result 取 ``SEND_CODE_RESULTS`` 之一）。"""
    _inc(_SEND_CODE, result=str(result or "failed"))


def record_send_code_failure(reason: str) -> None:
    """记一次申请页发码失败原因（reason 取 ``SEND_CODE_FAILURE_REASONS`` 之一）。"""
    _inc(_SEND_CODE_FAILURE, reason=str(reason or "upstream_unavailable"))


def record_submit(result: str) -> None:
    """记一次申请提交结果（result 取 ``SUBMIT_RESULTS`` 之一）。"""
    _inc(_SUBMIT, result=str(result or "failed"))


def record_check(result: str) -> None:
    """记一次匿名账号存在性探测结果（result 取 ``CHECK_RESULTS`` 之一）。"""
    _inc(_CHECK, result=str(result or "unknown"))

def record_verify(result: str) -> None:
    """记一次归属核验凭据结果（result 取 ``VERIFY_RESULTS`` 之一，Issue #6300）。"""
    _inc(_VERIFY, result=str(result or "invalid"))


def record_sync(action: str, reason: str = "") -> None:
    """记一次建号/登录后的申请邮箱同步结果（action 取 ``SYNC_ACTIONS`` 之一）。"""
    _inc(_SYNC, action=str(action or "failed"), reason=str(reason or "none"))


#: 发码失败的错误码 → 计数器 result 口径（与 ``settings._verification_failure`` 的状态码分流一致）。
_SEND_CODE_ERROR_RESULTS = {
    "RATE_LIMITED": "rate_limited",
    "IP_LIMITED": "rate_limited",
    "CODE_SEND_FAILED": "send_failed",
    "CODE_STORE_FAILED": "store_failed",
    "EMAIL_INVALID": "email_invalid",
}


def send_code_result_from_verdict(verdict: dict | None) -> str:
    """把验码服务返回的 verdict 归一成 ``SEND_CODE_RESULTS`` 里的标签。"""
    verdict = verdict or {}
    if verdict.get("ok"):
        return "ok"
    return _SEND_CODE_ERROR_RESULTS.get(str(verdict.get("error_code") or ""), "failed")