from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


ACI_VERSION = "v1"
ACI_SUPPORTED_VERSIONS = (ACI_VERSION,)


class View(str, Enum):
    INDEX = "index"
    SUMMARY = "summary"
    OVERVIEW = "overview"
    SOURCE = "source"
    EVIDENCE = "evidence"
    AGGREGATE = "aggregate"


class Visibility(str, Enum):
    PRIV = "priv"
    TEAM = "team"
    ORG = "org"


VISIBILITY_ORDER = {Visibility.PRIV: 0, Visibility.TEAM: 1, Visibility.ORG: 2}


class Lifecycle(str, Enum):
    ACTIVE = "active"
    RETIRED = "retired"
    REDACTED = "redacted"


class ClaimState(str, Enum):
    ACTIVE = "active"
    WEAKENED = "weakened"
    SUPERSEDED = "superseded"
    CONTRADICTED = "contradicted"
    NEEDS_REVIEW = "needs_review"


class WriteOp(str, Enum):
    STAGE = "stage"
    PUBLISH = "publish"
    RETIRE = "retire"
    REDACT = "redact"
    CLAIM_STATE = "claim_state"
    RESTORE_REDACTION = "restore_redaction"
    SET_CEILING = "set_ceiling"


class ApprovalState(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class RedactionAction(str, Enum):
    REDACT = "redact"
    RESTORE = "restore"


class AuditOutcome(str, Enum):
    SUCCEEDED = "succeeded"
    REFUSED = "refused"
    CONFLICTED = "conflicted"
    INVALIDATED = "invalidated"
    STAGED = "staged"


class ReadOp(str, Enum):
    RESOLVE = "resolve"
    READ = "read"
    SEARCH = "search"
    ASSEMBLE = "assemble"
    NAVIGATE = "navigate"
    CITE = "cite"
    MATERIALIZE = "materialize"
    CHANGES = "changes"


class AccessOutcome(str, Enum):
    FOUND = "found"
    EMPTY = "empty"
    NOT_FOUND = "not_found"


class WriteOutcome(str, Enum):
    OK = "ok"
    CONFLICT = "conflict"
    INVALID = "invalid"
    DENIED = "denied"


@dataclass(frozen=True)
class Envelope:
    principal: str
    scope: str
    purpose: str = ""
    clearance: Visibility = Visibility.TEAM


@dataclass(frozen=True)
class SearchFilter:
    unit_key_prefix: str = ""


@dataclass(frozen=True)
class Artifact:
    unit_key: str
    view: View
    visibility: Visibility
    status: Lifecycle
    content_hash: str


@dataclass(frozen=True)
class Citation:
    id: str
    source_ref: str
    source_hash: str
    verified: bool = False


@dataclass(frozen=True)
class Claim:
    id: str
    state: ClaimState = ClaimState.ACTIVE
    evidence: tuple[str, ...] = ()
    unit_key: str = ""
    statement: str = ""


@dataclass(frozen=True)
class CitedClaim:
    claim: Claim
    citations: tuple[Citation, ...] = ()


@dataclass(frozen=True)
class Edge:
    src: str
    rel: str
    dst: str


@dataclass(frozen=True)
class Manifest:
    version: int
    scope: str
    ceiling: Visibility
    artifacts: tuple[Artifact, ...] = ()
    claims: tuple[Claim, ...] = ()
    citations: tuple[Citation, ...] = ()
    edges: tuple[Edge, ...] = ()


@dataclass(frozen=True)
class ProductionContribution:
    artifacts: tuple[Artifact, ...] = ()
    claims: tuple[Claim, ...] = ()
    citations: tuple[Citation, ...] = ()
    edges: tuple[Edge, ...] = ()
    retire: tuple[str, ...] = ()
    drop_edges: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Approval:
    id: str
    action: WriteOp
    scope: str
    target_hash: str
    requester: str
    approver: Optional[str]
    state: ApprovalState


@dataclass(frozen=True)
class RedactionRecord:
    hash: str
    action: RedactionAction
    reason: str
    approval_id: str
    actor: str
    version: int


@dataclass(frozen=True)
class StagedBlob:
    hash: str
    scope: str
    principal: str


@dataclass(frozen=True)
class AuditEvent:
    actor: str
    action: WriteOp
    scope: str
    purpose: str
    base_version: Optional[int]
    new_version: Optional[int]
    idem_key: Optional[str]
    outcome: AuditOutcome
    approval_id: Optional[str]
    reason: str


@dataclass(frozen=True)
class AccessEvent:
    actor: str
    operation: ReadOp
    scope: str
    purpose: str
    version: Optional[int]
    outcome: AccessOutcome
    unit_key: str = ""
    view: str = ""
    query: str = ""
    result_count: int = 0
    content_hash: str = ""


@dataclass(frozen=True)
class WriteResult:
    outcome: WriteOutcome
    version: Optional[int] = None
    detail: str = ""


@dataclass(frozen=True)
class VerifyReport:
    scope: str
    version: int
    exists: bool
    well_formed: bool
    manifest_hash_matches: bool
    redacted_hashes: tuple[str, ...]


@dataclass(frozen=True)
class ScopeInfo:
    scope: str
    ceiling: Visibility
    current_version: Optional[int]


@dataclass(frozen=True)
class ScopeState:
    scope: str
    ceiling: Visibility
    current_version: Optional[int]
    next_version: int
    redacted_hashes: tuple[str, ...] = ()
    idempotency: dict[str, tuple[str, int]] = field(default_factory=dict)
    approvals: tuple[Approval, ...] = ()


@dataclass(frozen=True)
class NavigatedUnit:
    unit_key: str
    hops: int


@dataclass(frozen=True)
class VersionChanges:
    scope: str
    since_version: int
    versions: tuple[int, ...]


@dataclass(frozen=True)
class Capabilities:
    api_version: str = ACI_VERSION
    supported_versions: tuple[str, ...] = ACI_SUPPORTED_VERSIONS
    hcap: int = 2
    views: tuple[View, ...] = tuple(View)
    visibilities: tuple[Visibility, ...] = tuple(Visibility)
    max_budget: int = 32
    max_search_limit: int = 64


@dataclass(frozen=True)
class Op:
    kind: str
    artifact: Optional[Artifact] = None
    unit_key: Optional[str] = None
    edge: Optional[Edge] = None
    src: Optional[str] = None
    dst: Optional[str] = None


@dataclass(frozen=True)
class StagedContent:
    content_hash: str
    scope: str
    principal: str
    duplicate: bool = False

@dataclass(frozen=True)
class ContentDraft:
    view: View
    content: str


@dataclass(frozen=True)
class ArtifactRecord:
    unit_key: str
    visibility: Visibility
    citations: tuple[Citation, ...]
    claims: tuple[Claim, ...]
    contents: tuple[ContentDraft, ...]


@dataclass(frozen=True)
class ProductionPlan:
    records: tuple[ArtifactRecord, ...] = ()
    edges: tuple[Edge, ...] = ()
    retire: tuple[str, ...] = ()
    drop_edges: tuple[tuple[str, str], ...] = ()
