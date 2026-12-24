"""Worker-job claim 资格规格（组合式 Specification；只拼既有 WHERE 谓词）。

本模块把原先内联在 ``claim_sandbox_probe_job`` SQL 串里的资格判定拆成可组合规格，
默认组合与重构前逐字等价（对照见 ``tests/mgmt/test_claim_eligibility.py``）；
事务/锁/租约/limit/退避/同 Provider 互斥仍留在原查询，本模块不执行 SQL。

- ``ProviderEnabledSpec``：业务 job 仅 ``p.enabled=1``；``validate_cred`` 不受限；
- ``PlatformValidationSpec``：业务分支要求 ``validation_status='valid'``（非 DevBox
  legacy ``''`` 视为可用，DevBox ``''`` 不可派发）；``validate_cred`` 可领
  pending/validating 及 DevBox legacy ``''``（存量升级补种自愈入口）；
- ``WorkerCapabilitySpec``：``job_type`` 须在 Worker 声明集合内（版本闸在上游）；
- ``TemplateReadySpec``：claim 层不筛模板行（模板 READY 是入队期约束）；
  ``sql()`` 返回 ``applied=False`` 的 no-op 谓词，退役谓词留给入队/巡检专项复用。

组合：``fragment`` 与 ``params`` 顺序一致，调用方按
``base_params + tuple(built["params"]) + tail_params`` 拼接。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

VALIDATION_VALID = "valid"
VALIDATION_IN_FLIGHT = ("pending", "validating")
LEGACY_EMPTY_VALIDATION = ""
LEGACY_OPTIONAL_PLATFORM = "devbox"
VALIDATE_CRED_JOB = "validate_cred"

CLAIM_STAGE = "claim"
TEMPLATE_READY_REASON = "TEMPLATE_READY_IS_ENQUEUE_TIME_GATE"
NO_CAPABILITY_REASON = "NO_CAPABLE_JOB"

NOOP_FRAGMENT = "1=1"
FALSE_FRAGMENT = "1=0"

# 与 ``sandbox_template_model.effective_template_status`` 的 disabled 判定同源：
# 这些是「模板终态退役」，不允许再作为派发目标（入队/巡检处处置，不是 claim）。
TEMPLATE_TERMINAL_SOURCE_STATUSES = ("failed", "missing")
TEMPLATE_DISABLED_REVIEW_STATUSES = (
    "disabled", "offline", "offline_pending", "deprecated", "needs_reprobe",
)
TEMPLATE_TABLE = "grape_t_sandbox_templates"


def _sql_list(values: Iterable[Any]) -> str:
    """常量枚举 → SQL 字面量列表（仅内部常量使用，不接受用户输入）。"""
    items = []
    for value in values:
        text = str(value).replace("'", "''")
        items.append("'" + text + "'")
    return "(" + ",".join(items) + ")"


@dataclass(frozen=True)
class SpecSql:
    """一个规格产出的 SQL 片段与参数（可直接拼进 WHERE ... AND <fragment>）。"""

    fragment: str
    params: tuple = ()
    applied: bool = True
    reason: str = ""

    def as_tuple(self) -> tuple[str, tuple]:
        return self.fragment, tuple(self.params)

    def describe(self) -> dict:
        return {"fragment": self.fragment, "params": list(self.params),
                "applied": self.applied, "reason": self.reason}


@dataclass(frozen=True)
class EligibilityContext:
    """生成 SQL 时的表别名/阶段上下文（不持有任何连接或数据）。"""

    job_alias: str = "j"
    provider_alias: str = "p"
    stage: str = CLAIM_STAGE


class EligibilitySpec(ABC):
    """资格规格：``sql(ctx)`` 返回可组合的 SQL 片段与参数。"""

    name: str = "spec"

    @abstractmethod
    def sql(self, ctx: EligibilityContext) -> SpecSql:
        """输出该规格的布尔谓词（不读取数据、不做 Python 侧过滤）。"""

    def all_of(self, *others: EligibilitySpec) -> AllOfEligibility:
        return AllOfEligibility(self, *others)

    def any_of(self, *others: EligibilitySpec) -> AnyOfEligibility:
        return AnyOfEligibility(self, *others)

    def describe(self, ctx: EligibilityContext) -> list[dict]:
        built = self.sql(ctx)
        return [{"spec": self.name, **built.describe()}]


class _CompositeEligibility(EligibilitySpec):
    """组合规格共用实现：子片段逐个加括号后用 AND/OR 连接。"""

    _operator = " AND "

    def __init__(self, *specs: EligibilitySpec, name: str = "") -> None:
        children = tuple(s for s in specs if s is not None)
        if not children:
            raise ValueError("eligibility composite requires at least one spec")
        self._children = children
        if name:
            self.name = name

    @property
    def children(self) -> tuple[EligibilitySpec, ...]:
        return self._children

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        parts = [child.sql(ctx) for child in self._children]
        fragment = self._operator.join(f"({part.fragment})" for part in parts)
        params = tuple(param for part in parts for param in part.params)
        reasons = [part.reason for part in parts if part.reason]
        # applied = 「至少一条子规格真正参与筛选」；reason 汇总 no-op 规格的说明
        # （例如 TemplateReadySpec 在 claim 阶段的入队期约束说明）。
        return SpecSql(fragment, params,
                       applied=any(part.applied for part in parts),
                       reason="; ".join(dict.fromkeys(reasons)))

    def describe(self, ctx: EligibilityContext) -> list[dict]:
        out: list[dict] = []
        for child in self._children:
            out.extend(child.describe(ctx))
        return out


class AllOfEligibility(_CompositeEligibility):
    """全部子规格同时成立（AND）。"""

    name = "all_of"
    _operator = " AND "


class AnyOfEligibility(_CompositeEligibility):
    """任一子规格成立（OR）；用于 validate_cred / 业务 job 两个分支。"""

    name = "any_of"
    _operator = " OR "


class ProviderEnabledSpec(EligibilitySpec):
    """Provider 启用闸：业务 job 只在 ``enabled=1`` 的 Provider 上派发。"""

    name = "provider_enabled"

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        return SpecSql(f"{ctx.provider_alias}.enabled=1")


class PlatformValidationSpec(EligibilitySpec):
    """平台 + 凭据校验闸（DevBox 延迟校验口径，文档 §10.22.0）。

    两个分支的判据不同，故用 ``scope`` 明确选择：

    - ``business``：``valid`` 才可领；非 DevBox 的 legacy ``''`` 视为可用；
      DevBox ``''`` 不可派发。
    - ``validate_cred``：可领 ``pending`` / ``validating`` 与 DevBox legacy ``''``。
    """

    name = "platform_validation"
    BUSINESS = "business"
    VALIDATE_CRED = VALIDATE_CRED_JOB

    def __init__(self, scope: str = BUSINESS) -> None:
        if scope not in (self.BUSINESS, self.VALIDATE_CRED):
            raise ValueError(f"unknown platform validation scope: {scope!r}")
        self.scope = scope

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        provider = ctx.provider_alias
        if self.scope == self.VALIDATE_CRED:
            fragment = (
                f"(COALESCE({provider}.validation_status,'') IN {_sql_list(VALIDATION_IN_FLIGHT)} "
                f"OR (COALESCE({provider}.validation_status,'')='{LEGACY_EMPTY_VALIDATION}' "
                f"AND COALESCE({provider}.platform,'')='{LEGACY_OPTIONAL_PLATFORM}'))"
            )
        else:
            fragment = (
                f"(COALESCE({provider}.validation_status,'')='{VALIDATION_VALID}' "
                f"OR (COALESCE({provider}.validation_status,'')='{LEGACY_EMPTY_VALIDATION}' "
                f"AND COALESCE({provider}.platform,'')<>'{LEGACY_OPTIONAL_PLATFORM}'))"
            )
        return SpecSql(fragment)


class WorkerCapabilitySpec(EligibilitySpec):
    """能力声明白名单：只有 Worker 显式声明（且版本可信）的 job_type 才投递。"""

    name = "worker_capability"

    def __init__(self, allowed_job_types: Iterable[Any] | None) -> None:
        self.allowed_job_types = tuple(dict.fromkeys(
            str(item).strip() for item in (allowed_job_types or ()) if str(item).strip()))

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        if not self.allowed_job_types:
            return SpecSql(FALSE_FRAGMENT, (), reason=NO_CAPABILITY_REASON)
        placeholders = ",".join("?" * len(self.allowed_job_types))
        return SpecSql(f"{ctx.job_alias}.job_type IN ({placeholders})",
                       self.allowed_job_types)


class JobTypeSpec(EligibilitySpec):
    """job 类型分支选择器（validate_cred 分支 / 业务分支）。"""

    name = "job_type"

    def __init__(self, job_type: str, *, negate: bool = False, name: str = "") -> None:
        self.job_type = str(job_type)
        self.negate = bool(negate)
        if name:
            self.name = name

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        operator = "<>" if self.negate else "="
        literal = _sql_list((self.job_type,))[1:-1]
        return SpecSql(f"{ctx.job_alias}.job_type{operator}{literal}")


class TemplateReadySpec(EligibilitySpec):
    """模板 READY 规格：claim 阶段不筛模板行（真实规格，非空壳）。

    设计 §10.7.4 已明确「模板源 READY 校验、容量检查由 mgmt 在入队时做」；claim
    只做 enabled / validation / 能力 / 退避 / 互斥。``check_template`` 的职责正是
    校验 draft/disabled/retired 模板，claim 若先按模板终态筛行会自相矛盾。

    因此本规格在 claim 阶段输出 ``applied=False`` 的 no-op 谓词并携带 reason：
    它参与组合（位置、参数、描述都在），但不改变任何一行的可领性。模板终态退役
    的真实谓词保留在 :meth:`job_template_retired_predicate`，供入队/巡检专项
    （P2）复用——retired/disabled 模板绑定 job 的清理与拦截不在 claim 层做。
    """

    name = "template_ready"
    reason = TEMPLATE_READY_REASON

    def __init__(self, template_table: str = TEMPLATE_TABLE) -> None:
        self.template_table = template_table

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        return SpecSql(NOOP_FRAGMENT, (), applied=False, reason=self.reason)

    def job_template_retired_predicate(self, job_alias: str = "j",
                                       template_alias: str = "tpl") -> tuple[str, tuple]:
        """job 绑定的模板是否「终态退役」的 SQL 谓词（入队/巡检/P2 复用）。

        未登记模板行不算退役（谓词为 false，fail-open），避免把历史 job 误判死。
        """
        job, template = job_alias, template_alias
        fragment = (
            f"EXISTS (SELECT 1 FROM {self.template_table} {template} "
            f"WHERE {template}.id={job}.template_db_id AND ("
            f"COALESCE({template}.source_status,'') IN "
            f"{_sql_list(TEMPLATE_TERMINAL_SOURCE_STATUSES)} "
            f"OR COALESCE({template}.review_status,'') IN "
            f"{_sql_list(TEMPLATE_DISABLED_REVIEW_STATUSES)} "
            f"OR COALESCE({template}.missing_since,'')<>''))"
        )
        return fragment, ()


def claim_eligibility_spec(allowed_job_types: Iterable[Any] | None) -> EligibilitySpec:
    """claim 的唯一资格组合：能力白名单 ∧ (validate_cred 分支 ∨ 业务分支)。"""
    return AllOfEligibility(
        WorkerCapabilitySpec(allowed_job_types),
        AnyOfEligibility(
            AllOfEligibility(
                JobTypeSpec(VALIDATE_CRED_JOB, name="job_class_validate_cred"),
                PlatformValidationSpec(PlatformValidationSpec.VALIDATE_CRED),
                name="validate_cred_branch",
            ),
            AllOfEligibility(
                JobTypeSpec(VALIDATE_CRED_JOB, negate=True, name="job_class_business"),
                ProviderEnabledSpec(),
                PlatformValidationSpec(PlatformValidationSpec.BUSINESS),
                TemplateReadySpec(),
                name="business_branch",
            ),
            name="job_class",
        ),
        name="claim_eligibility",
    )


def claim_eligibility_sql(allowed_job_types: Iterable[Any] | None, *,
                          ctx: EligibilityContext | None = None) -> dict:
    """生成 claim 资格片段（供查询拼接、测试断言与报告取用）。"""
    context = ctx or EligibilityContext()
    spec = claim_eligibility_spec(allowed_job_types)
    built = spec.sql(context)
    return {
        "fragment": built.fragment,
        "params": list(built.params),
        "applied": built.applied,
        "reason": built.reason,
        "specs": spec.describe(context),
    }
