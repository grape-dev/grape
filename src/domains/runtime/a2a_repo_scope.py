"""A2A 仓库作用域解析（Issue #3055 C 项 / Issue #4091 解析单点收敛）。

两张值对象/策略类收敛本单新增的仓库解析逻辑，`routes/webhook.py` 只做一行转发
（巨型路由文件不承载实现）：

- :class:`RepoKeyResolution` —— 裸 ``owner/repo`` → 全 provider 候选集反查
  ``managed_repos``（mgmt 域读口 ``repo_key_in_candidates``，不直连外域表）。
  **Issue #4091**：未命中不再回落到平台默认前缀（原 ``defaulting to ...`` 会把
  bot 账号当仓库属主继续打上游 → 404 被 ``defer to downstream`` 吞掉，跨仓交办
  静默丢失）；改为返回结构化 :class:`ResolutionError`，`resolve_a2a_repo_key`
  只返回**已注册**的键，猜键只以 ``probe_key`` 形态供可达性探测使用。
- :class:`IssueRepoScope` —— 越仓反查作用域：``issue`` 表属 runtime 域（本域直连合法），
  但只把**同 provider** 他仓的同编号当作「仓库不匹配」的正向证据；跨平台同编号
  （gitee #1 与 gitcode #1）是完全不同的单，不得互证。

SQL 只出现在本模块（``issue`` = runtime 域基表，归属见
configs/table_ownership.json），跨域读一律走 mgmt public。
"""

from dataclasses import dataclass, field

from src.kernel.config import log
from src.kernel.repo_key import (
    A2A_TARGET_LOOKUP_FAILED,
    A2A_TARGET_NOT_MANAGED,
    outbound_repo_key_error,
)

__all__ = [
    "ResolutionError",
    "RepoKeyResolution",
    "resolve_a2a_repo_key",
    "resolve_a2a_repo_scope",
    "resolve_a2a_target",
    "outbound_target_error",
    "bot_account_names",
    "IssueRepoScope",
]

#: 解析来源（``resolution_source``，与 Issue #4091 Spec 的枚举对齐）。
#: ``explicit`` = 调用方显式给出带 provider 前缀的 repository（Spec 的 caller_param 同义）；
#: ``managed_repos`` = 裸 owner/repo 候选键命中已注册仓库；
#: ``""`` = 解析失败（未注册 / 读口异常），禁止出站。
RESOLUTION_SOURCE_EXPLICIT = "explicit"
RESOLUTION_SOURCE_MANAGED = "managed_repos"
RESOLUTION_SOURCE_NONE = ""
#: ``a2a_event_evidence`` = managed_repos 未命中，但候选键下已有被受理的 A2A 事件
#: （Issue #5193：handoff 已受理即视为已知目标，查询侧不得再判未托管）。
RESOLUTION_SOURCE_EVENT_EVIDENCE = "a2a_event_evidence"


@dataclass(frozen=True)
class ResolutionError:
    """A2A 目标仓解析失败的结构化结果（事件终态 / 响应 detail 共用形态）。

    ``repo_key`` 恒为空串（解析失败无可派发键，防止值对象被误复用为派发键）；
    真正的候选全集见 ``attempted_keys``——运维据此区分「注册遗漏」与「拼写错误」。
    """

    code: str
    repository: str = ""
    repo_key: str = ""
    attempted_keys: tuple[str, ...] = field(default_factory=tuple)
    resolution_source: str = RESOLUTION_SOURCE_NONE

    def as_dict(self) -> dict:
        """响应 detail / 事件 payload 的公共字段（键名固定，禁止调用点改名）。"""
        return {
            "error_code": self.code,
            "repository": self.repository,
            "repo_key": self.repo_key,
            "attempted_keys": list(self.attempted_keys),
            "resolution_source": self.resolution_source,
        }

    def message(self) -> str:
        """面向调用方的可读原因（不含 token / 内部路径 / 场景信息）。"""
        return (
            f"目标仓库解析失败（{self.code}）：repository='{self.repository}' 不在本平台"
            f"已注册仓库内（候选键 {list(self.attempted_keys)}），"
            f"请先在平台上托管该仓库或校正 owner/repo 拼写后重试"
        )


@dataclass(frozen=True)
class RepoKeyResolution:
    """裸仓库名的 repo_key 解析结果（候选集 + 是否在 managed_repos 命中）。

    Issue #4091：``resolved=False`` 时本对象**不提供可用于派发的键**——
    ``repo_key`` 置空，猜键只经 ``probe_key`` 暴露（仅用于可达性探测/日志），
    派发必须走 ``resolved=True`` 的 ``repo_key``。
    """

    repository: str
    candidates: tuple[str, ...] = field(default_factory=tuple)
    repo_key: str = ""
    resolved: bool = False
    resolution_source: str = RESOLUTION_SOURCE_NONE
    lookup_failed: bool = False
    probe_key: str = ""

    @property
    def attempted_keys(self) -> tuple[str, ...]:
        """尝试过的候选键（未命中时用于错误码回执）。"""
        return self.candidates

    @classmethod
    def resolve(cls, repository: str) -> "RepoKeyResolution":
        from src.kernel.repo_key import to_repo_key, repo_key_candidates

        repo = str(repository or "").strip()
        if not repo:
            return cls(repository="", repo_key="")
        if ":" in repo:
            # 显式 provider 前缀 = 调用方参数，不经 managed_repos 反查
            return cls(repository=repo, candidates=(repo,), repo_key=to_repo_key(repo),
                       resolved=True, resolution_source=RESOLUTION_SOURCE_EXPLICIT)
        cands = tuple(repo_key_candidates(repo))
        lookup_failed = False
        try:
            from src.domains.mgmt import public as mgmt_public
            hit = mgmt_public.repo_key_in_candidates(list(cands))
        except Exception as exc:  # 读口异常：Issue #4091 起不再回落默认前缀
            log.warning(f"A2A repo resolution: managed_repos lookup failed for {repo!r}: {exc}")
            hit, lookup_failed = "", True
        if hit:
            return cls(repository=repo, candidates=cands, repo_key=hit, resolved=True,
                       resolution_source=RESOLUTION_SOURCE_MANAGED)
        return cls(repository=repo, candidates=cands, repo_key="", probe_key=to_repo_key(repo),
                   resolved=False, lookup_failed=lookup_failed)

    def error(self) -> ResolutionError | None:
        """解析失败 → 结构化错误；已解析（或空 repository）返回 None。"""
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
        """未命中 managed_repos 时的结构化告警文案（调用方打日志，单一文案来源）。

        Issue #4091：不再出现 ``defaulting to '<provider>:<account>/<repo>'``——
        该文案正是「把账号名当属主继续出站」的事故路径。
        """
        err = self.error()
        if err is None:
            return ""
        return (f"A2A repo resolution failed: code={err.code} repository={self.repository!r} "
                f"attempted_keys={list(self.candidates)} "
                f"resolution_source={self.resolution_source or 'none'} "
                f"lookup_failed={self.lookup_failed}; owner/provider are NOT defaulted "
                f"(Issue #4091)")


def resolve_a2a_repo_scope(repository: str) -> RepoKeyResolution:
    """``legacy`` 别名：仅保留给旧测试/旧 import，生产路径一律走 :func:`resolve_a2a_target`。

    Issue #5193：为避免「解析单点」名义下重新引入 status / handoff 双入口分叉，
    本函数直接委托规范实现（含受理事件证据判定），不要在新代码里调用它。
    """
    return resolve_a2a_target(repository)


def resolve_a2a_target(repository: str) -> RepoKeyResolution:
    """A2A 两侧统一的「托管目标」判定（Issue #5193，status 与 handoff 共用）。

    判定顺序（两侧完全一致）：
    1. 显式 provider 前缀 / ``managed_repos`` 命中 → 直接解析成功；
    2. managed_repos 未命中时，在归一后的候选键里查**是否已有被受理的 A2A 事件**
       （:func:`event_store.find_accepted_a2a_repo_key`）。命中即视为「handoff 已
       受理过该仓库」，``resolution_source=a2a_event_evidence``、``repo_key`` 取
       实际落库键——status 据此能查到交办事件，不再误报 ``A2A_TARGET_NOT_MANAGED``；
    3. 两者皆无 → 返回未解析结果，两侧据同一 ``error()``/``attempted_keys`` 报
       一致的托管校验错误（候选键可完整定位差异）。
    """
    resolution = RepoKeyResolution.resolve(repository)
    if resolution.resolved or not resolution.repository:
        return resolution
    # ``find_accepted_a2a_repo_key`` 自身已吞读口异常并返回空串（fail-closed，
    # 不把「读口故障」误判成「有证据」），此处无需再包 try/except。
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
    """裸/带前缀仓库名 → 已注册 repo_key；未注册/读口异常返回 ``""``（Issue #4091）。

    原实现未命中回落默认前缀并返回猜键，调用方据此继续打上游（必然 404）。
    现在失败即空串 + 结构化告警，调用方必须走 fail-fast（落事件终态）分支。
    """
    resolution = RepoKeyResolution.resolve(repository)
    if not resolution.repository:
        return ""
    if not resolution.resolved:
        log.warning(resolution.failure_warning())
        return ""
    return resolution.repo_key


def bot_account_names() -> set[str]:
    """bot 账号名集合（managed_repos.bot_username + 全局 bot 名单，小写）。

    跨域走 mgmt public；读口异常 → 空集合（硬校验的其余项仍然生效）。
    """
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
    """出站前 owner/repo 硬校验（返回空串=通过，否则错误码）。

    与 :func:`src.kernel.repo_key.outbound_repo_key_error` 的分工：kernel 只做
    纯形态校验，本函数负责注入 bot 账号名单（唯一需要读 mgmt 的输入）。
    已注册校验由 :class:`RepoKeyResolution` / ``repo_registered_any`` 在入口门禁
    完成——两者合起来即 Spec 要求的「非空、非账号名、必须在 managed_repos 内」。

    ``resolution_source == managed_repos``（键由注册表命中）或调用方显式
    ``skip_provider_check``（可达性补录后已注册）时跳过运行时 provider 枚举——
    注册表证据强于平台卡目录，枚举退化不得把已注册仓判成非法前缀（审查 Required）。

    Issue #5466：同一注册表证据也意味着跳过账号名启发式（``skip_account_check``）——
    已注册仓允许 ``bot_username == owner`` 的自反部署形态；未注册/derived 键
    （``resolution_source`` 为空）仍按既有语义拒绝账号名属主。
    """
    names = bot_account_names() if account_names is None else account_names
    return outbound_repo_key_error(
        repo_key, names,
        skip_provider_check=(skip_provider_check
                             or resolution_source == RESOLUTION_SOURCE_MANAGED),
        skip_account_check=(skip_account_check
                            or resolution_source == RESOLUTION_SOURCE_MANAGED))


class IssueRepoScope:
    """单个 repo_key 的越仓反查作用域（同 provider 才互证）。"""

    def __init__(self, repo_key: str):
        from src.kernel.repo_key import parse_repo_key
        self.repo_key = str(repo_key or "")
        self.provider = parse_repo_key(self.repo_key)[0] or ""

    def other_repo_with_issue(self, issue_number) -> str:
        """本仓之外、**同 provider** 且存在该编号的 repo_key；无证据返回 ""。"""
        from src.kernel.issue_ident import is_native_issue_ident, native_issue_number

        if not self.repo_key or not is_native_issue_ident(issue_number):
            return ""
        num = native_issue_number(issue_number)
        try:
            from src.kernel.session_manager import db, db_lock
            with db_lock:
                c = db.cursor()
                c.execute(
                    # 前缀相等用 substr，不用 LIKE：provider 允许下划线，而 `_` 是 LIKE
                    # 的单字符通配 → `LIKE 'a_b:%'` 会误命中 `aXb:...`（P2-6 全仓纪律）。
                    "SELECT repo_key FROM issue WHERE issue_number=? AND repo_key<>? "
                    "AND substr(repo_key, 1, ?) = ? LIMIT 1",
                    (num, self.repo_key, len(self.provider) + 1,
                     f"{self.provider}:"))
                row = c.fetchone()
                return str(row[0]) if row and row[0] else ""
        except Exception as exc:
            log.warning(f"A2A #2555: cross-repo issue lookup failed for "
                        f"repo={self.repo_key!r} issue=#{issue_number}: {exc}")
            return ""