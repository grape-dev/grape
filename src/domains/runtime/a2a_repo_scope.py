
import re
from dataclasses import dataclass, field

from src.kernel.config import log
from src.kernel.repo_key import (
    A2A_TARGET_LOOKUP_FAILED,
    A2A_TARGET_NOT_MANAGED,
    outbound_repo_key_error,
)
from src.kernel.repo_path import RepoPathError, validate_repo_path

__all__ = [
    "InvalidRepositoryError",
    "ResolutionError",
    "RepoKeyResolution",
    "normalize_a2a_repository",
    "resolve_a2a_repo_key",
    "resolve_a2a_repo_scope",
    "resolve_a2a_target",
    "outbound_target_error",
    "bot_account_names",
    "IssueRepoScope",
    "IssueRepoLookupError",
]

A2A_REPOSITORY_FORMAT_MESSAGE = (
    "repository must be at least 'owner/repo' format (nested namespace allowed)"
)
_PROVIDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class InvalidRepositoryError(ValueError):
    """A2A repository value is missing, malformed, or contains an illegal path segment."""


def normalize_a2a_repository(value) -> str:
    if not isinstance(value, str):
        raise InvalidRepositoryError(A2A_REPOSITORY_FORMAT_MESSAGE)
    raw = value.strip()
    if not raw:
        raise InvalidRepositoryError(A2A_REPOSITORY_FORMAT_MESSAGE)
    provider = ""
    path = raw
    if ":" in raw:
        provider, _, path = raw.partition(":")
        if not _PROVIDER_ID_PATTERN.fullmatch(provider):
            raise InvalidRepositoryError(A2A_REPOSITORY_FORMAT_MESSAGE)
    if ":" in path or path.startswith("/") or path.endswith("/"):
        raise InvalidRepositoryError(A2A_REPOSITORY_FORMAT_MESSAGE)
    try:
        normalized_path = validate_repo_path(path)
    except RepoPathError:
        raise InvalidRepositoryError(A2A_REPOSITORY_FORMAT_MESSAGE) from None
    return f"{provider}:{normalized_path}" if provider else normalized_path

RESOLUTION_SOURCE_EXPLICIT = "explicit"
RESOLUTION_SOURCE_MANAGED = "managed_repos"
RESOLUTION_SOURCE_NONE = ""
RESOLUTION_SOURCE_EVENT_EVIDENCE = "a2a_event_evidence"


@dataclass(frozen=True)
class ResolutionError:

    code: str
    repository: str = ""
    repo_key: str = ""
    attempted_keys: tuple[str, ...] = field(default_factory=tuple)
    resolution_source: str = RESOLUTION_SOURCE_NONE

    def as_dict(self) -> dict:
        return {
            "error_code": self.code,
            "repository": self.repository,
            "repo_key": self.repo_key,
            "attempted_keys": list(self.attempted_keys),
            "resolution_source": self.resolution_source,
        }

    def message(self) -> str:
        return (
            f"目标仓库解析失败（{self.code}）：repository='{self.repository}' 不在本平台"
            f"已注册仓库内（候选键 {list(self.attempted_keys)}），"
            f"请先在平台上托管该仓库或校正 owner/repo 拼写后重试"
        )


@dataclass(frozen=True)
class RepoKeyResolution:

    repository: str
    candidates: tuple[str, ...] = field(default_factory=tuple)
    repo_key: str = ""
    resolved: bool = False
    resolution_source: str = RESOLUTION_SOURCE_NONE
    lookup_failed: bool = False
    probe_key: str = ""

    @property
    def attempted_keys(self) -> tuple[str, ...]:
        return self.candidates

    @classmethod
    def resolve(cls, repository: str) -> "RepoKeyResolution":
        from src.kernel.repo_key import to_repo_key, repo_key_candidates

        repo = str(repository or "").strip()
        if not repo:
            return cls(repository="", repo_key="")
        if ":" in repo:
            return cls(repository=repo, candidates=(repo,), repo_key=to_repo_key(repo),
                       resolved=True, resolution_source=RESOLUTION_SOURCE_EXPLICIT)
        cands = tuple(repo_key_candidates(repo))
        lookup_failed = False
        try:
            from src.domains.mgmt import public as mgmt_public
            hit = mgmt_public.repo_key_in_candidates(list(cands))
        except Exception as exc:
            log.warning(f"A2A repo resolution: managed_repos lookup failed for {repo!r}: {exc}")
            hit, lookup_failed = "", True
        if hit:
            return cls(repository=repo, candidates=cands, repo_key=hit, resolved=True,
                       resolution_source=RESOLUTION_SOURCE_MANAGED)
        return cls(repository=repo, candidates=cands, repo_key="", probe_key=to_repo_key(repo),
                   resolved=False, lookup_failed=lookup_failed)

    def error(self) -> ResolutionError | None:
        if self.resolved or not self.repository:
            return None
        return ResolutionError(
            code=(A2A_TARGET_LOOKUP_FAILED if self.lookup_failed else A2A_TARGET_NOT_MANAGED),
            repository=self.repository,
            repo_key="",
            attempted_keys=self.candidates,
            resolution_source=self.resolution_source,
        )

    def failure_warning(self) -> str:
        err = self.error()
        if err is None:
            return ""
        return (f"A2A repo resolution failed: code={err.code} repository={self.repository!r} "
                f"attempted_keys={list(self.candidates)} "
                f"resolution_source={self.resolution_source or 'none'} "
                f"lookup_failed={self.lookup_failed}; owner/provider are NOT defaulted "
                f"(Issue #4091)")


def resolve_a2a_repo_scope(repository: str) -> RepoKeyResolution:
    return resolve_a2a_target(repository)


def resolve_a2a_target(repository: str) -> RepoKeyResolution:
    resolution = RepoKeyResolution.resolve(repository)
    if resolution.resolved or not resolution.repository:
        return resolution
    from src.domains.runtime.event_store import find_accepted_a2a_repo_key
    hit_key = find_accepted_a2a_repo_key(resolution.candidates)
    if not hit_key:
        return resolution
    return RepoKeyResolution(
        repository=resolution.repository,
        candidates=resolution.candidates,
        repo_key=hit_key,
        resolved=True,
        resolution_source=RESOLUTION_SOURCE_EVENT_EVIDENCE,
        lookup_failed=resolution.lookup_failed,
    )


def resolve_a2a_repo_key(repository: str) -> str:
    resolution = RepoKeyResolution.resolve(repository)
    if not resolution.repository:
        return ""
    if not resolution.resolved:
        log.warning(resolution.failure_warning())
        return ""
    return resolution.repo_key


def bot_account_names() -> set[str]:
    try:
        from src.domains.mgmt import public as mgmt_public
        names = mgmt_public.get_all_bot_usernames() or []
    except Exception as exc:
        log.warning(f"A2A target hard check: bot username lookup failed: {exc}")
        return set()
    return {str(n).strip().lower() for n in names if str(n).strip()}


def outbound_target_error(repo_key: str, account_names=None, *,
                          resolution_source: str = "",
                          skip_provider_check: bool = False,
                          skip_account_check: bool = False) -> str:
    names = bot_account_names() if account_names is None else account_names
    return outbound_repo_key_error(
        repo_key, names,
        skip_provider_check=(skip_provider_check
                             or resolution_source == RESOLUTION_SOURCE_MANAGED),
        skip_account_check=(skip_account_check
                            or resolution_source == RESOLUTION_SOURCE_MANAGED))


class IssueRepoLookupError(RuntimeError):
    pass


class IssueRepoScope:

    def __init__(self, repo_key: str):
        from src.kernel.repo_key import parse_repo_key
        self.repo_key = str(repo_key or "")
        self.provider = parse_repo_key(self.repo_key)[0] or ""

    def other_repo_with_issue(self, issue_number) -> str:
        from src.kernel.issue_ident import is_native_issue_ident, native_issue_number

        if not self.repo_key or not is_native_issue_ident(issue_number):
            return ""
        num = native_issue_number(issue_number)
        try:
            from src.domains.runtime import public as rt
            row = rt.read_one_any(
                "issue_other_repo_by_number",
                (num, self.repo_key, len(self.provider) + 1, f"{self.provider}:"))
        except Exception as exc:
            log.error(f"A2A #7399: cross-repo issue lookup failed for "
                      f"repo={self.repo_key!r} issue=#{issue_number}: {exc}")
            raise IssueRepoLookupError(
                f"cross-repo issue lookup unavailable for repo={self.repo_key!r} "
                f"issue=#{issue_number}: {exc}") from exc
        return str(row[0]) if row and row[0] else ""