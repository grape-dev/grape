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

TEMPLATE_TERMINAL_SOURCE_STATUSES = ("failed", "missing")
TEMPLATE_DISABLED_REVIEW_STATUSES = (
    "disabled", "offline", "offline_pending", "deprecated", "needs_reprobe",
)
TEMPLATE_TABLE = "grape_t_sandbox_templates"


def _sql_list(values: Iterable[Any]) -> str:
    items = []
    for value in values:
        text = str(value).replace("'", "''")
        items.append("'" + text + "'")
    return "(" + ",".join(items) + ")"


@dataclass(frozen=True)
class SpecSql:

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

    job_alias: str = "j"
    provider_alias: str = "p"
    stage: str = CLAIM_STAGE


class EligibilitySpec(ABC):

    name: str = "spec"

    @abstractmethod
    def sql(self, ctx: EligibilityContext) -> SpecSql:
        pass

    def all_of(self, *others: EligibilitySpec) -> AllOfEligibility:
        return AllOfEligibility(self, *others)

    def any_of(self, *others: EligibilitySpec) -> AnyOfEligibility:
        return AnyOfEligibility(self, *others)

    def describe(self, ctx: EligibilityContext) -> list[dict]:
        built = self.sql(ctx)
        return [{"spec": self.name, **built.describe()}]


class _CompositeEligibility(EligibilitySpec):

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
        return SpecSql(fragment, params,
                       applied=any(part.applied for part in parts),
                       reason="; ".join(dict.fromkeys(reasons)))

    def describe(self, ctx: EligibilityContext) -> list[dict]:
        out: list[dict] = []
        for child in self._children:
            out.extend(child.describe(ctx))
        return out


class AllOfEligibility(_CompositeEligibility):

    name = "all_of"
    _operator = " AND "


class AnyOfEligibility(_CompositeEligibility):

    name = "any_of"
    _operator = " OR "


class ProviderEnabledSpec(EligibilitySpec):

    name = "provider_enabled"

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        return SpecSql(f"{ctx.provider_alias}.enabled=1")


class PlatformValidationSpec(EligibilitySpec):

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

    name = "template_ready"
    reason = TEMPLATE_READY_REASON

    def __init__(self, template_table: str = TEMPLATE_TABLE) -> None:
        self.template_table = template_table

    def sql(self, ctx: EligibilityContext) -> SpecSql:
        return SpecSql(NOOP_FRAGMENT, (), applied=False, reason=self.reason)

    def job_template_retired_predicate(self, job_alias: str = "j",
                                       template_alias: str = "tpl") -> tuple[str, tuple]:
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
