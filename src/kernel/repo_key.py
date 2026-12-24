"""repo_key 统一转换工具：跨平台全局唯一标识的单一入口。

约定：
- 内部/DB 存储：repo_key = "<provider>:<owner>/<repo>"，如 "gitcode:owner/repo"。
- 外部/前端：一律无前缀 "owner/repo"。
- 业务代码禁止自行拼/剥前缀，统一走本模块。
"""

import contextvars
import logging
import threading

from src.kernel.ports import vcs_cards as _vcs_cards

# 与 src.kernel.config 同一 logger（stdlib 单例，同名字即同对象）：不引入
# kernel→config 的导入依赖，同时保留统一的 handler/上下文过滤器。
_log = logging.getLogger("devops-bot")


# 请求级仓库平台上下文：由 API 中间件从 X-Repo-Key 头写入（前端打开某仓时携带）。
# 仅影响「裸 owner/repo」的默认平台推导，带前缀的输入一律原样尊重——同名仓跨平台
# 隔离靠这一处收敛，业务代码零改动。
_REQUEST_REPO_KEY: contextvars.ContextVar = contextvars.ContextVar(
    "grape_request_repo_key", default="")


def set_request_repo_key(repo_key: str):
    """中间件入口：写入本请求的平台上下文（非带前缀键则不生效）。"""
    _rk = (repo_key or "").strip()
    if ":" in _rk and "/" in _rk:
        return _REQUEST_REPO_KEY.set(_rk)
    return _REQUEST_REPO_KEY.set("")


def reset_request_repo_key(token) -> None:
    try:
        _REQUEST_REPO_KEY.reset(token)
    except Exception:
        pass


def current_request_provider(owner_repo: str = "") -> str:
    """本请求上下文的平台前缀（无上下文返回空串）。

    只对「同一个仓」生效：请求头里是 A 仓、代码解析的是 B 仓时不套用平台，
    保持原来的 gitcode 缺省——避免把跨仓操作误导向当前页面的平台。
    """
    _rk = _REQUEST_REPO_KEY.get() or ""
    if ":" not in _rk:
        return ""
    _prov, _bare = _rk.split(":", 1)
    if owner_repo and _bare.strip().lower() != str(owner_repo).strip().lower():
        return ""
    return _prov


def to_repo_key(owner_repo: str, provider: str = "") -> str:
    """owner/repo → <provider>:owner/repo；已带前缀则幂等返回原值。

    provider 缺省顺序：显式入参 → 请求上下文（X-Repo-Key）→ gitcode。
    """
    if not owner_repo:
        return ""
    if ":" in owner_repo:
        return owner_repo
    _p = provider or current_request_provider(owner_repo) or "gitcode"
    return f"{_p}:{owner_repo}"


def bare_matches(bound_repo_key: str, repo: str) -> bool:
    """无前缀 repo 是否就是 bound 仓库（只比 owner/repo，忽略 provider）。

    会话收窄要在解析前先用它判断：否则 to_repo_key 会把无前缀 repo 默认成
    gitcode 前缀，非 gitcode 绑定（github:o/r）的合法请求被误判越权。
    """
    if not bound_repo_key or not repo or ":" in repo:
        return False
    return repo.strip().lower() == from_repo_key(bound_repo_key).strip().lower()


def from_repo_key(repo_key: str) -> str:
    """gitcode:owner/repo → owner/repo（前端展示 / URL / API 输出）。"""
    if not repo_key:
        return ""
    return repo_key.split(":", 1)[-1] if ":" in repo_key else repo_key


def _namespace_provider(provider: str) -> bool:
    """该 provider 是否支持多级命名空间（provider/subgroup/repo）。

    GitLab 家族：仓库全路径 = `<组>/<子组>/.../<仓>`，故 owner 段本身可能含 `/`。
    Issue #3580 复审（对齐 PR #1854）：判据走平台卡方言（card.dialect == "gitlab"），
    自建实例卡（如 gitlab-corp）与内置 gitlab 同族——不引入平台名字面量枚举。
    卡不可用（未绑定端口/装载失败）时按不支持处理 = 存量语义零变化。
    """
    if not provider:
        return False
    try:
        card = _vcs_cards.get_platform_card(provider)
    except Exception:
        return False
    return bool(card is not None and getattr(card, "dialect", "") == "gitlab")


def provider_for_repo(owner_repo: str = "", repo_key: str = "") -> str:
    """解析仓库的真实平台前缀：请求上下文/显式 repo_key/仓库登记（不再默认 gitcode）。"""
    bare = str(owner_repo or "").strip().strip("/")
    if bare and ":" in bare:
        head, _, rest = bare.partition(":")
        rest = rest.strip().strip("/")
        if head and rest:
            return head.strip().lower()
    _ctx = current_request_provider(bare)
    if _ctx:
        return _ctx
    rk = str(repo_key or "").strip()
    if rk and ":" in rk:
        prov, _, rest = rk.partition(":")
        rest_bare = rest.strip().strip("/")
        if prov and (not bare or rest_bare.lower() == bare.lower()):
            return prov.strip().lower()
    if not bare or "/" not in bare:
        return ""
    try:
        providers = sorted(p.lower() for p in _catalog_providers() if p)
    except Exception:
        providers = []
    matched = []
    candidates = {p: canonical_repo_key(f"{p}:{bare}") for p in providers}
    stored = {k.lower() for k in _managed_repo_keys_ci_many(list(candidates.values()))}
    for candidate, key in candidates.items():
        if key.lower() in stored:
            matched.append(candidate)
    if "/" in bare:
        namespaces = [p for p in matched if _namespace_provider(p)]
        if len(namespaces) == 1:
            return namespaces[0]
    if len(matched) == 1:
        return matched[0]
    return ""


def parse_repo_key(repo_key: str) -> tuple[str, str, str]:
    """gitcode:owner/repo → (provider, owner, repo)。无前缀时 provider 默认 'gitcode'。

    GitLab 家族按**最后一段**切分（owner 可含子组）：`gitlab-corp:grp/sub/proj`
    → ('gitlab-corp', 'grp/sub', 'proj')；其它平台保持首个 `/` 切分（零回归）。
    """
    if not repo_key:
        return "gitcode", "", ""
    provider, _, owner_repo = repo_key.partition(":")
    if not owner_repo:
        provider, owner_repo = "gitcode", repo_key
    provider = provider or "gitcode"
    if _namespace_provider(provider):
        owner, _, repo = owner_repo.rpartition("/")
        return provider, owner, repo
    owner, _, repo = owner_repo.partition("/")
    return provider, owner, repo


def repo_address(row: dict) -> tuple[str, str, str]:
    """托管行的可访问地址 (provider, owner, slug)。

    唯一事实源是仓库的路径段：``full_name`` 优先（改名后最新），其次 ``repo_key``。
    ``repo_name`` 不参与——元数据刷新曾把 VCS 展示名（如中文名）写进该列，拿它拼
    ``/repos/{owner}/{repo_name}`` 恒定 404，探活据此把正常仓库判成已删除。凡拼地址
    的地方都取这里，别再基于 ``repo_name`` 现算一份。
    """
    provider, owner, slug = parse_repo_key(str(row.get("repo_key") or ""))
    full_name = str(row.get("full_name") or "").strip()
    if "/" in full_name:
        full_owner, _, full_slug = full_name.rpartition("/")
        if full_owner and full_slug:
            return provider, full_owner, full_slug
    return provider, owner or "", slug or ""


def split_owner_repo(owner_repo: str) -> tuple[str, str]:
    """owner/repo（或 gitcode:owner/repo）→ (owner, repo)，兼容带/不带前缀。

    GitLab 家族按最后一段切分（子组命名空间）；其它平台首个 `/` 切分（零回归）。
    """
    if not owner_repo:
        return "", ""
    provider = ""
    if ":" in owner_repo:
        provider, _, owner_repo = owner_repo.partition(":")
    if _namespace_provider(provider):
        owner, _, repo = owner_repo.rpartition("/")
        return owner, repo
    owner, _, repo = owner_repo.partition("/")
    return owner, repo


def _warn(msg: str) -> None:
    _log.warning(msg)


def canonical_repo_key(repo_key: str) -> str:
    """规范化 repo_key 的外形：provider 前缀小写，owner/repo 大小写原样保留。

    Issue #3397：仓库路径大小写的权威口径是 VCS 实际路径（`full_name`），
    provider 前缀只做小写归一。本函数**不做**大小写猜测（不查库、不改 owner/repo
    写法），供纯函数路径使用；需要按已存数据回填权威写法时用
    `canonicalize_repo_key` / `resolve_repo_key_ci`。
    伪仓库（`chat:xxx`）与无前缀裸键幂等返回。
    """
    s = (repo_key or "").strip()
    if not s:
        return ""
    provider, sep, rest = s.partition(":")
    if not sep or "/" not in rest:
        return f"{provider.lower()}:{rest}" if sep else s
    owner, _, repo = rest.partition("/")
    return f"{provider.lower()}:{owner}/{repo}"


def repo_key_casefold(repo_key: str) -> str:
    """repo_key 的大小写不敏感比较形态（canonical 外形 + casefold）。"""
    return canonical_repo_key(repo_key).casefold()


def same_repo_key(left: str, right: str) -> bool:
    """两个 repo_key 是否指向同一仓库（大小写不敏感，provider 前缀小写归一）。"""
    if not left or not right:
        return False
    return repo_key_casefold(left) == repo_key_casefold(right)


def repo_key_claim_fold(value: str) -> str:
    """认领比较的 repo_key 折叠形态：只折 ASCII A-Z，非 ASCII 原样保留。

    认领 SQL 用 ``LOWER(t.repo_key)`` 与候选比较，Python 判官必须逐字节同口径，
    否则混大小写任务在候选预览与实际认领之间分叉（Issue #7246）。SQLite 内置
    ``LOWER()`` 只折 ASCII，与本函数逐字节一致；MySQL ``LOWER()`` 按列 collation
    转换（生产 ``utf8mb4_general_ci`` 会折非 ASCII 大写），故非 ASCII 大小写变体
    的等价只在 SQLite 成立，MySQL 上仅保证 ASCII 大小写一致（见迁移 202612170008
    残留风险）。
    """
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch
                   for ch in str(value or ""))


def _managed_repo_keys_ci(key: str) -> "set[str]":
    """managed_repos 中与 key 大小写不敏感相等的 repo_key 集合。"""
    return _managed_repo_keys_ci_many([key])


def _managed_repo_keys_ci_many(keys) -> "set[str]":
    """managed_repos 中与任一候选键大小写不敏感相等的 repo_key 集合（经 mgmt 投影口）。"""
    wanted = [str(k or "").lower() for k in keys if k]
    if not wanted:
        return set()
    try:
        from src.kernel.subgroup_routing import lookup_managed_repo_keys
        rows = lookup_managed_repo_keys(tuple(wanted))
    except Exception as e:
        _log.warning(f"resolve_repo_key_ci projection lookup failed ({wanted!r}): {e}")
        return set()
    if rows is None:
        _log.warning(f"resolve_repo_key_ci projection unavailable ({wanted!r})")
        return set()
    return {str(r).strip() for r in rows if str(r or "").strip()}


def repo_keys_ci(repo_key: str) -> "set[str]":
    """已存登记（managed_repos）中与 repo_key 大小写不敏感相等的候选键集合。

    Issue #3397：`resolve_repo_key_ci` 与歧义诊断（404 文案）共用同一查询口径，
    避免「反查一处、诊断另一处」的漂移。未登记 / 查询失败 → 空集。
    """
    key = canonical_repo_key(repo_key)
    if not key or ":" not in key:
        return set()
    return _managed_repo_keys_ci(key)


def resolve_repo_key_ci(repo_key: str) -> str:
    """按大小写不敏感在已存仓库登记（managed_repos）中反查权威 repo_key。

    Issue #3397 读取侧兜底：
    - 精确命中优先（原样返回请求键对应的已存写法）；
    - 精确未命中再按大小写不敏感查回**唯一**已存键；
    - 模糊命中多条（同一 owner 下仅大小写不同的多个仓库）→ 视为歧义，
      返回空串并告警，**禁止合并**；
    - 未登记 / 查询失败 → 返回空串（调用方保留原键语义）。
    """
    key = canonical_repo_key(repo_key)
    if not key or ":" not in key:
        return ""
    keys = repo_keys_ci(key)
    if key in keys:
        return key
    if len(keys) == 1:
        return next(iter(keys))
    if len(keys) > 1:
        _log.warning(f"resolve_repo_key_ci({key!r}) ambiguous: {sorted(keys)}")
    return ""


def canonicalize_repo_key(repo_key: str) -> str:
    """把 repo_key 归一为已存登记的权威写法（无登记/歧义时保留 canonical 外形）。

    写入侧（webhook / 注入）使用：让 `repo_key` 及其派生的 `REPO_*` 与 VCS 实际
    路径逐字符一致，避免全小写路径被固化成唯一口径。
    """
    key = canonical_repo_key(repo_key)
    if not key:
        return ""
    resolved = resolve_repo_key_ci(key)
    return resolved or key


def canonicalize_repo_full_name(owner_repo: str, provider: str = "gitcode") -> str:
    """把 `owner/repo` 归一为已存登记的权威写法（无前缀全名，含真实大小写）。"""
    key = canonicalize_repo_key(to_repo_key(owner_repo, provider))
    return from_repo_key(key)


def _catalog_providers() -> set[str]:
    """平台前缀名单：数据驱动单一入口，禁止平台字面量枚举。

    权威 = 平台卡注册表（configs/platforms/*.json + DB 卡，platform_card 统一
    装载）；注册表导入失败**或返回空集**时直接扫卡目录文件名兜底——与主路径
    同源同集（对称，不会出现主路径可见、兜底不可见的 403），仍不引入字面量。

    空集不等于「没有平台」：未绑定 vcs_cards 端口的进程（装配缺失的 insight
    角色等）调用注册表会抛 PortNotBound，已绑定但卡装载失败的进程会返回空集，
    两者都必须兜底，否则本进程算出的候选集只剩裸键 —— 非默认前缀仓库在
    check_repo_access 恒 403。
    """
    try:
        providers = {str(p).lower() for p in _vcs_cards.list_vcs_platforms() if p}
    except Exception:
        providers = set()
    return providers or _catalog_providers_from_dir()


def _repo_root_dir() -> str:
    """仓库根（含 configs/platforms 的目录）：向上查找，源码/部署层级变化都稳。

    旧实现用 dirname(dirname(abspath(__file__))) 得 `<repo>/src`，再拼
    configs/platforms → `<repo>/src/configs/platforms`（不存在），目录扫描
    恒空集且被 except 静默吞掉。

    2026-11-19：worker 安装目录（`grape-worker/src/kernel/...`）在旧版本里没有
    `configs/`，向上找不到就返回一个不存在的猜测路径，日志每进程一条
    `platform catalog fallback failed: '<安装目录>/configs/platforms'`。
    现在：① 支持 `GRAPE_CONFIG_DIR` 显式指定；② 卡目录已随 worker 包下发，
    查找会命中它；③ 真找不到时返回空串，让调用方按「本安装未带卡」处理。
    """
    import os as _os
    env_dir = _os.environ.get("GRAPE_CONFIG_DIR", "").strip()
    if env_dir:
        # GRAPE_CONFIG_DIR 允许指向仓库根或 configs 目录；返回「configs 的父目录」口径。
        for cand in (env_dir, _os.path.join(env_dir, "configs")):
            if _os.path.isdir(_os.path.join(cand, "platforms")):
                return _os.path.dirname(cand.rstrip("/\\"))
    start = _os.path.dirname(_os.path.abspath(__file__))
    cur = start
    while cur and cur != _os.path.dirname(cur):
        if _os.path.isdir(_os.path.join(cur, "configs", "platforms")):
            return cur
        cur = _os.path.dirname(cur)
    return ""


def _catalog_providers_from_dir() -> set[str]:
    """卡目录兜底：configs/platforms/*.json 文件名即平台名（无字面量）。

    缺席（未随包下发的安装，如老 worker）→ debug 一条，不当告警：该进程不用卡。
    目录在但为空 → warning（部署布局异常，需定位）。
    """
    import os as _os
    root = _repo_root_dir()
    if not root:
        _log.debug("platform catalog not present in this install; provider catalog fallback skipped")
        return set()
    _dir = _os.path.join(root, "configs", "platforms")
    try:
        names = {f[:-len(".json")].lower() for f in _os.listdir(_dir)
                 if f.endswith(".json")}
    except Exception as _e:
        _warn(f"platform catalog fallback failed: {_e}")
        return set()
    if not names:
        _warn(f"platform catalog fallback empty: {_dir}")
    return names


def provider_prefixes() -> set[str]:
    """repo_key 合法 provider 前缀集：已注册平台 + 默认前缀。

    供入参校验做前缀白名单（#1790/#1786）：只放行平台卡注册表内（或目录兜底）
    的 provider，未知前缀（如 `foo:owner/repo`）不得当作合规 repo_key 静默入库。
    空集兜底不误拒默认平台：未带平台卡的进程仍接受默认 `gitcode:` 前缀。
    """
    return _catalog_providers() | {"gitcode"}


def strip_provider_prefix(owner: str) -> str:
    """剥离 owner 段的 provider 前缀（gitcode:/github:/gitee:…），URL/workspace 拼接用。

    Issue #466：带前缀路径（/api/repos/gitcode:owner/repo、/api/git-repo/github:owner/repo）
    的 owner path 段含前缀；token 解析需要带前缀 repo_key（幂等），但上游 URL /
    clone_url / workspace 须用裸 owner。前缀集由 _catalog_providers 数据驱动派生
    ——禁止平台字面量枚举（S85 全仓派生清零 / platform_whitelist_ratchet）。
    未知前缀原样返回。
    """
    s = str(owner or "")
    low = s.lower()
    for p in _catalog_providers():
        if low.startswith(f"{p}:"):
            return s[len(p) + 1:]
    return s


# Issue #4087：仓库身份畸形输入的结构化错误码（出站前硬校验统一口径）。
REPO_IDENTITY_ERR_INVALID = "INVALID_REPO_FULL_NAME"
REPO_IDENTITY_ERR_OWNER_IS_BOT = "REPO_OWNER_IS_BOT"
REPO_IDENTITY_ERR_OWNER_RESERVED = "REPO_IDENTITY_RESERVED_WORD"

_RESERVED_OWNER_SEGMENTS = frozenset({
    "repos", "issues", "pulls", "api", "v5", "user", "orgs",
    "search", "commits", "branches", "milestones", "projects",
})

# 仓库身份来源（任务终态可审计：是谁给出的 owner/repo）。
REPO_IDENTITY_SOURCE_INVOKED = "invoked"
REPO_IDENTITY_SOURCE_FALLBACK = "fallback"


def _identity_warn(msg: str) -> None:
    """身份派生告警：优先走 config.log（统一 handler/上下文过滤器），失败静默。"""
    try:
        from src.kernel.config import log as _cfg_log
        _cfg_log.warning(msg)
    except Exception:
        pass


# Issue #7350：非法 REPO_FULL_NAME 是批量账号错位（实测 22 种取值，单窗峰值
# 156 条/10 分钟），逐任务告警会把同一条事实刷成刷屏噪声。回退 WARNING 按
# (非法取值, repo_key) 每窗口一条，计数交给 grape_repo_identity_invalid_total。
_IDENTITY_FALLBACK_DEDUPE_WINDOW_SECONDS = 3600.0
_IDENTITY_FALLBACK_DEDUPE_MAX_KEYS = 4096
_identity_fallback_deduper = None
_identity_fallback_deduper_lock = threading.Lock()


def _get_identity_fallback_deduper():
    global _identity_fallback_deduper
    if _identity_fallback_deduper is None:
        with _identity_fallback_deduper_lock:
            if _identity_fallback_deduper is None:
                from src.kernel.log_dedupe import WindowDeduper
                _identity_fallback_deduper = WindowDeduper(
                    _IDENTITY_FALLBACK_DEDUPE_WINDOW_SECONDS,
                    max_keys=_IDENTITY_FALLBACK_DEDUPE_MAX_KEYS)
    return _identity_fallback_deduper


def reset_repo_identity_fallback_dedupe() -> None:
    """清空回退告警去重窗口（测试/运维用；不触碰任何业务状态）。"""
    with _identity_fallback_deduper_lock:
        if _identity_fallback_deduper is not None:
            _identity_fallback_deduper.reset()


def _warn_identity_fallback(repository: str, repo_key: str) -> None:
    """回退告警按 (非法取值, repo_key) 去重：窗口内首条输出完整告警。"""
    decision = _get_identity_fallback_deduper().note(f"{repository!r}\x1f{repo_key!r}")
    if not decision.emit_full:
        return
    _suffix = (f" ({decision.folded} repeats in previous window)"
               if decision.folded else "")
    _identity_warn(f"derive_repo_identity: REPO_FULL_NAME missing/invalid "
                   f"(repository={repository!r}), fallback to repo_key={repo_key!r}"
                   f"{_suffix}")


def _metric_provider(provider: str) -> str:
    """指标 provider 标签：只放行平台卡白名单，未知前缀折叠为 ``other``。"""
    p = str(provider or "").strip().lower()
    if not p:
        return "gitcode"
    try:
        allowed = provider_prefixes()
    except Exception:
        allowed = {"gitcode"}
    return p if p in allowed else "other"


def _identity_provider(repository: str = "", repo_key: str = "") -> str:
    """身份切分所用的 provider 方言：取带 `provider:` 前缀的那一侧，缺省 gitcode。

    REPO_FULL_NAME（repository）通常是剥前缀的裸名，方言只能从 `repo_key` 拿；
    两者都带前缀时以 `repository` 为准（它是身份事实源）。两者都无前缀时，
    用请求上下文或仓库登记解析真实 provider，避免把 GitLab 子组仓库按
    gitcode 的首段切分判成非法。
    """
    for raw in (repository, repo_key):
        s = str(raw or "").strip()
        if not s or s.startswith("chat:") or ":" not in s:
            continue
        prov, _, rest = s.partition(":")
        if prov and rest:
            return prov
    probe = from_repo_key(str(repository or "").strip())
    if not probe or probe.startswith("chat:"):
        probe = from_repo_key(str(repo_key or "").strip())
    if probe and not probe.startswith("chat:") and "/" in probe:
        from src.kernel.db_errors import DB_ERRORS

        try:
            resolved = provider_for_repo(probe)
            if resolved:
                return resolved
        except DB_ERRORS as exc:
            _identity_warn(f"derive_repo_identity: provider_for_repo degraded "
                           f"(repository={repository!r}, probe={probe!r}): {exc}")
    return "gitcode"


def _split_owner_name(segment: str, provider: str) -> tuple[str, str]:
    """按 provider 方言切 owner/name；复用 parse_repo_key，不复制子组切分逻辑。

    GitLab 家族（多级命名空间）按最后一段切分：`grp/sub/proj` → owner `grp/sub`、
    name `proj`；其余平台首个 `/` 切分（零回归）。未带 `/` 的段不是合法仓库全名。
    """
    if not segment or "/" not in segment:
        return "", ""
    _prov, owner, name = parse_repo_key(f"{provider or 'gitcode'}:{segment}")
    return owner, name


def _resolve_identity(repository: str = "", repo_key: str = "", bot_accounts=()) -> dict:
    """**唯一**的仓库身份解析实现：一次判据同时产出身份、来源与错误码。

    `derive_repo_identity`（身份三元组）、`repo_identity_source`（来源）与
    `resolve_repo_identity`（身份+来源+错误码）都只是本函数的视图——禁止再写第二份
    「owner/name 均非空」判据，否则会出现「身份实际回退成 repo_key、来源却标
    invoked」的分叉（PR #2186 复审 Required 1），也禁止再写第二套 owner/name 切分
    （复审 Required 2）。

    判据（Issue #1660）：
    - 优先拆 `repository`（可带 provider 前缀，先剥前缀），owner 与 name 均非空 → invoked；
    - 否则回退拆 `repo_key`（伪仓库 `chat:` 除外）并告警 → fallback；
    - 两者都拆不出 → 空身份，`source` 为空串（无来源可归因），有仓库上下文时
      `error=INVALID_REPO_FULL_NAME`（与「无仓库上下文」的一般对话区分开）。
    """
    provider = _identity_provider(repository, repo_key)
    _cand_repository = from_repo_key((repository or "").strip())
    owner, name = _split_owner_name(_cand_repository, provider)
    source = REPO_IDENTITY_SOURCE_INVOKED if (owner and name) else ""
    if owner and name:
        # Issue #3397：REPO_FULL_NAME 与 repo_key 指向同一仓库但大小写不同 →
        # 告警（调用方应在注入前用 canonicalize_repo_key 归一权威写法）。
        _rk_full = from_repo_key((repo_key or "").strip())
        if _rk_full and _rk_full != _cand_repository \
                and _rk_full.casefold() == _cand_repository.casefold():
            _identity_warn(f"derive_repo_identity: repository/repo_key casing differ "
                           f"(repository={repository!r}, repo_key={repo_key!r})")
    if not (owner and name):
        owner, name = "", ""
        rk = (repo_key or "").strip()
        if rk and not rk.startswith("chat:"):
            owner, name = _split_owner_name(from_repo_key(rk), provider)
            if owner and name:
                source = REPO_IDENTITY_SOURCE_FALLBACK
                _warn_identity_fallback(repository, rk)
            else:
                owner, name = "", ""
    _repository = (repository or "").strip()
    _rk = (repo_key or "").strip()
    has_context = ((bool(_repository) and not _repository.startswith("chat:"))
                   or (bool(_rk) and not _rk.startswith("chat:")))
    if not (owner and name):
        if has_context:
            _identity_warn(f"derive_repo_identity: cannot derive owner/name "
                           f"(repository={repository!r}, repo_key={repo_key!r})")
        return {"full_name": "", "owner": "", "name": "", "source": "",
                "error": REPO_IDENTITY_ERR_INVALID if has_context else ""}
    return {"full_name": f"{owner}/{name}", "owner": owner, "name": name,
            "source": source,
            "error": validate_owner_repo(owner, name, bot_accounts, provider=provider)}


def derive_repo_identity(repository: str = "", repo_key: str = "") -> tuple[str, str, str]:
    """由 REPO_FULL_NAME（repository）统一派生 (full_name, owner, name)。

    Issue #1660：Agent 任务 env 注入的唯一事实源是 REPO_FULL_NAME，**禁止**用触发人
    账号（ACCOUNT/exec_account）充当 REPO_OWNER。规则：
    - 优先拆 `repository`（允许带 provider 前缀，先剥前缀）；
    - `repository` 为空/无法拆出 owner+name 时，回退拆分 `repo_key` 并告警；
    - 二者均为空或伪仓库（`chat:`）→ 返回 ("", "", "")，由调用方决定不注入。

    实现在 `_resolve_identity`（与来源/错误码同一处判据）。
    """
    res = _resolve_identity(repository, repo_key)
    return res["full_name"], res["owner"], res["name"]


def is_repo_full_name_form(value: str, provider: str = "") -> bool:
    """剥 provider 前缀后是否形如 ``owner/name``（GitLab 子组 owner 可含 ``/``）。

    纯属主名/账号名（无 ``/``）、空段、``.``/``..`` 与多段仓库名都不是合法全名。
    provider 缺省从值自身前缀解析，无前缀按 gitcode 方言（首个 ``/`` 切分）。
    """
    raw = str(value or "").strip()
    if not raw or raw.startswith("chat:"):
        return False
    prov = provider or _identity_provider(raw)
    owner, name = _split_owner_name(from_repo_key(raw), prov)
    if not (owner and name):
        return False
    return validate_owner_repo(owner, name, provider=prov) == ""


def sanitize_injected_repo_full_name(repository: str, repo_key: str = "", *,
                                     source: str = "", provider: str = "") -> str:
    """注入侧拒绝非法 ``REPO_FULL_NAME``，返回应注入的合法裸全名（Issue #7350）。

    注入层的唯一校验入口：剥 provider 前缀后必须形如 ``owner/name``。账号名/纯属主名
    （``grape_bot``、``XOcto`` 等无 ``/`` 的值）一律不进 env——它们不是仓库身份，
    让下游按 ``repo_key`` 派生三元组才是正确仓库。非法取值登记
    ``grape_repo_identity_invalid_total{source,provider}`` 后可归因，而不再只靠下游
    WARNING 回退。

    返回：
    - 合法：剥前缀后的裸全名（``gitcode:Owner/Repo`` → ``Owner/Repo``）；
    - 非法：``repo_key`` 派生出的合法全名（repo_key 也拆不出时为空串）；
    - 空/伪仓库（``chat:``）：原样返回，不计数（无仓库上下文，不属于非法注入）。
    """
    raw = str(repository or "").strip()
    if not raw or raw.startswith("chat:"):
        return raw
    prov = provider or _identity_provider(raw, repo_key)
    if is_repo_full_name_form(raw, prov):
        return from_repo_key(raw)
    try:
        from src.kernel.repo_identity_metrics import record_invalid
        record_invalid(source, _metric_provider(prov))
    except Exception:
        pass
    full, _, _ = derive_repo_identity(repo_key, repo_key)
    return full or ""


REPO_IDENTITY_ENV_KEYS = ("REPO_FULL_NAME", "REPO_OWNER", "REPO_NAME")


def write_repo_identity_env(env: dict, full_name: str, owner: str, name: str) -> list:
    """把仓库身份三元组写为给定派生值，返回被改写的键名（仅不一致时改写）。

    改名回写与一致性收敛都经此落 env，键序与写回循环只在 kernel 维护一份。
    """
    changed = []
    for key, value in zip(REPO_IDENTITY_ENV_KEYS, (full_name, owner, name)):
        if str(env.get(key) or "").strip() != value:
            env[key] = value
            changed.append(key)
    return changed


def enforce_repo_identity_env(env: dict, repo_key: str = "") -> list:
    """让任务 env 的仓库身份三元组收敛到同一仓库（Issue #4819）。

    ``REPO_FULL_NAME`` 是唯一事实源（缺失回退 ``repo_key``）；``derive_repo_identity``
    判据失败或无仓库上下文时原样返回（不改写、不猜测）。三键各自有值但指向不同仓库时，
    按派生值改写不一致的键——技能用 ``--owner "$REPO_OWNER" --repo "$REPO_NAME"``
    拼出的命令才不会命中错误仓库（403/404）。

    返回被改写的键名列表；调用方据此决定是否写告警/快照标记（本函数不做 I/O）。
    """
    if not isinstance(env, dict):
        return []
    full = (env.get("REPO_FULL_NAME") or "").strip()
    rk = (repo_key or env.get("REPO_KEY") or "").strip()
    if not full and (not rk or rk.startswith("chat:")):
        return []
    try:
        canonical_full, owner, name = derive_repo_identity(full, rk)
    except Exception:  # noqa: BLE001 - 派生不可用时保持原值（零回归）
        return []
    if not canonical_full or not owner or not name:
        return []
    return write_repo_identity_env(env, canonical_full, owner, name)


def _bot_entry_blocks_owner(entry, low_owner: str, owner_id: str = "",
                            owner_owns_repo: "bool | None" = None) -> bool:
    """判断单条 bot 身份记录是否应拦截 owner（Issue #7136：按账号归属，不按名字）。

    名字只是「这条登记记录是否与本次 owner 相关」的筛子，拦不拦由账号事实决定：

    - 结构化 dict（出站代理路径的记录）：``owner_owns_repo=True``（仓库元数据证明该
      owner 名下就是这个仓）→ 放行，哪怕该账号同时被登记成平台 bot——个人 PAT 被配成
      平台 bot token 时，平台 bot 账号本来就是属主本人；
    - ``owner_owns_repo`` 不是显式 ``False``（``None``=上游不可判定）→ 放行：不可判定的
      事实不能当 bot 证据，否则上游一次抖动就把真实属主判成 bot（#7136 的原症状）；
    - 任一侧账号 id 缺失 → 放行（账号事实不可得 = fail-open，不得回落到名字等值，
      否则 #7136 的同名属主回归原样复现）；
    - 两侧 id 不同 → 放行（只是同名，不是同一个账号）；
    - 两侧 id 相同且 ``owner_owns_repo=False``（该账号名下没有这个仓）→ 拦截；
    - 纯字符串（旧口径，调用方没有账号事实输入）：保持 #4087 的名字等值拦截。

    登记记录的 ``type`` 不参与判定：gitcode/gitlab 对普通账号上报 ``user``，bot 凭据
    账号在同一接口上也是该值，用 type 当放行口等于让真 bot 免拦（拒绝只剩「平台未上报
    type」一种输入）。``verified`` 同理不参与——它只表示登记名与 bot 凭据 login 一致，
    而平台 bot 名就是由该 login 派生的，恒真。
    """
    if isinstance(entry, dict):
        username = str(entry.get("username") or entry.get("login") or "").strip()
        if not username or username.lower() != low_owner:
            return False
        if owner_owns_repo is not False:
            return False
        _bot_id = str(entry.get("id") or "").strip()
        _owner_id = str(owner_id or "").strip()
        if not _bot_id or not _owner_id:
            return False
        return _bot_id == _owner_id
    _name = str(entry or "").strip()
    return bool(_name) and _name.lower() == low_owner


def validate_owner_repo(owner: str, repo: str, bot_accounts=(), provider: str = "",
                        owner_id: str = "", owner_owns_repo: "bool | None" = None) -> str:
    """出站前硬校验 owner/repo（Issue #4087），返回空串=合法，否则结构化错误码。

    判据（对齐 Issue #4087 期望行为 2/3）：
    - ``INVALID_REPO_FULL_NAME``：owner 或 repo 为空 / 含路径分隔符（畸形路径不得进路由，
      否则会落到框架层 405，掩盖真正的身份错位）；``.`` / ``..`` 同样视为非法段。
    - ``REPO_OWNER_IS_BOT``：owner 段指向平台 bot 账号**且该账号名下不是这个仓**（把 bot
      账号当仓库属主是 404 ``Project not found`` 的直接根因）。

    归属事实由 ``owner_id`` / ``owner_owns_repo`` 传入（调用方经
    ``mgmt.public.get_owner_account_identity`` 解析）。拒绝需要**正向证据**：所有权
    ``owner_owns_repo`` 显式为 ``False`` 且两侧账号 id 相同；事实缺失一律放行。名字等值
    不构成证据：平台登记名由凭据 ``login`` 派生，该等值恒真，据此判 bot 会误杀同名属主。
    - ``REPO_IDENTITY_RESERVED_WORD``：owner 命中顶层 API 资源词（Issue #7596）——
      路由错位产生的 ``/repos/pulls/get`` 把 API 词当成 owner/repo；只校验 owner，
      repo 段维持原规则，避免误伤合法仓名 ``get``。

    GitLab 家族（多级命名空间）owner 允许含 ``/``——由 ``_namespace_provider`` 判定，
    其余平台 owner 段不得含 ``/``（零回归：gitcode/github 语义不变）。

    依赖声明（PR #2186 复审 Optional）：``_namespace_provider`` 读平台卡方言
    （``configs/platforms/*.json`` 装载的 vcs_cards 端口）。**卡不可用（端口未绑定 /
    装载失败）时按「非多级命名空间」处理 = fail-closed**：GitLab 子组仓库的
    ``grp/sub`` 会被判 ``INVALID_REPO_FULL_NAME``。因此部署时须随包下发平台卡目录
    （worker 包已内置 ``configs/platforms``，或由 ``GRAPE_CONFIG_DIR`` 指定），
    自建 GitLab 实例卡（``dialect: gitlab``）同理需在卡注册表内。
    """
    o = str(owner or "").strip()
    _provider_hint = provider
    if not _provider_hint and ":" in o:
        _provider_hint = o.partition(":")[0].strip().lower()
    # Issue #5403：裸 owner 与 `provider:<owner>` 等价——校验前先归一前缀，
    # 避免前缀写法绕过 bot 判定、裸写法又被同名误杀。
    if ":" in o:
        o = strip_provider_prefix(o)
    r = str(repo or "").strip()
    if not o or not r or o in (".", "..") or r in (".", "..") or "/" in r:
        return REPO_IDENTITY_ERR_INVALID
    resolved_provider = _provider_hint or provider_for_repo(f"{o}/{r}")
    if "/" in o and not _namespace_provider(resolved_provider or "gitcode"):
        return REPO_IDENTITY_ERR_INVALID
    low = o.lower()
    if low in _RESERVED_OWNER_SEGMENTS:
        return REPO_IDENTITY_ERR_OWNER_RESERVED
    for b in bot_accounts or ():
        if _bot_entry_blocks_owner(b, low, owner_id, owner_owns_repo):
            return REPO_IDENTITY_ERR_OWNER_IS_BOT
    return ""


def repo_identity_source(repository: str = "", repo_key: str = "") -> str:
    """仓库身份来源：invoked=直接来自 REPO_FULL_NAME；fallback=回退 repo_key；空=无。

    Issue #4087 期望行为 4：让「回退过一次」在任务终态可见。来源由
    ``_resolve_identity`` 产出（与身份同一处判据），不在这里重复判 ``/``。伪仓库
    （``chat:``）与全空返回空串（不注入，语义同 ``derive_repo_identity``）。
    """
    return _resolve_identity(repository, repo_key)["source"]


def resolve_repo_identity(repository: str = "", repo_key: str = "", bot_accounts=()) -> dict:
    """单点仓库身份解析视图：产出 (full_name, owner, name, source, error)（Issue #4087）。

    与 ``derive_repo_identity`` 同一实现（``_resolve_identity``），额外暴露 **来源** 与
    **结构化错误码**，供出站校验/任务终态消费：
    - 正常：``error=""``，``source`` 为 invoked/fallback；
    - 空/伪仓库：``error=INVALID_REPO_FULL_NAME``（二者本就为空/``chat:`` 时 error 空、
      与「无仓库上下文」区分）；此时 ``source`` 为空串（无可归因来源）；
    - 账号名占位（owner 为 bot）：``error=REPO_OWNER_IS_BOT``。

    owner/name 的切分按 provider 方言（``parse_repo_key``）进行，GitLab 子组全路径
    ``grp/sub/proj`` 得到 owner ``grp/sub``、name ``proj``，错误码校验同样带上 provider。
    """
    return _resolve_identity(repository, repo_key, bot_accounts)


def workspace_repo_dir(repo_key: str) -> str:
    """返回仓库在工作空间中的根目录（含 provider 隔离）。

    路径模式：{WORKSPACE_DIR}/{provider}/{owner}/{repo}
    provider 从 repo_key 前缀解析（gitcode: / github:），无前缀默认 'gitcode'。

    这样 gitcode:mm6667/blog 和 github:mm6667/blog 落到不同物理目录，
    避免 codebase mirror / issue worktree / project-info 跨平台冲突。
    """
    import os
    from src.kernel.config import WORKSPACE_DIR
    provider, owner, repo = parse_repo_key(repo_key)
    return os.path.join(WORKSPACE_DIR, provider or "gitcode", owner, repo)


def knowledge_obs_prefix(repo_key: str) -> str:
    """生成 OBS key 前缀：knowledge/{provider}/{owner}/{repo}

    Issue #190：统一 obs_key 生成，含 provider 前缀，避免跨 provider 同名仓库冲突。
    """
    provider, owner, repo = parse_repo_key(repo_key)
    return f"knowledge/{provider or 'gitcode'}/{owner}/{repo}"


def um_column_for_provider(provider: str) -> str:
    """根据 provider 字符串返回 unified_user_mapping 对应列名。

    gitcode → "gitcode_user"；github → "github_login"。
    D39/S59：其余平台（gitee 等无 um 列）返回空串，调用方须跳过——
    此前未知平台折叠 gitcode_user 会造成双向污染（绑定链把 gitee
    登录名写进 gitcode_user、归属兜底跨平台同名误命中，FR-17.1 反例）。
    """
    return _UM_PROVIDER_COLUMNS.get(provider or "", "")


# D39/S59：um 平台列白名单（存量列名；um 表退役归批次 1，新平台不再加列）
_UM_PROVIDER_COLUMNS = {"gitcode": "gitcode_user", "github": "github_login"}

# D44/S66：平台 login 与 grape 账号名**同源**的白名单（历史迁移形态：grape
# 账号名即 gitcode 登录名）。同源平台的协作者 login 可直接写 um 平台列；
# 异源平台（github login 是平台真名）必须按 login 解析 grape 账号（uid），
# 只绑 IM 身份——FR-21.2 语义，白名单派生而非平台名 if 分支。
_UM_LOGIN_IS_ACCOUNT = {"gitcode"}


def um_login_is_grape_account(provider: str) -> bool:
    """平台 login 是否与 grape 账号名同源（决定 um 写入策略，见上白名单注释）。"""
    return (provider or "") in _UM_LOGIN_IS_ACCOUNT


def um_column_for_repo(repo_key: str) -> str:
    """根据 repo_key 的 provider 返回 unified_user_mapping 对应列名。

    repo_key 为空时默认 gitcode_user（向后兼容，调用方从 grape_accounts.username 取值）。
    """
    provider, _, _ = parse_repo_key(repo_key)
    return um_column_for_provider(provider)


# baseline 知识文件名 → 中文名/描述映射（统一常量，避免多处硬编码不一致）
BASELINE_NAME_MAP = {
    "project-graph.md": "项目结构图谱",
    "project-capabilities.md": "项目能力清单",
    ".metadata.json": "项目元数据",
}
BASELINE_DESC_MAP = {
    "project-graph.md": "VOD 基线分析：项目代码结构图谱（模块/依赖/技术栈）",
    "project-capabilities.md": "VOD 基线分析：项目能力清单（功能特性/支持能力）",
    ".metadata.json": "VOD 基线分析：项目元数据（分析时间/分支/提交哈希）",
}
# fallback：文件名不在 MAP 中时使用
BASELINE_NAME_FALLBACK = "项目基线分析"
BASELINE_DESC_FALLBACK = "VOD 基线分析自动生成"


def repo_key_candidates(base: str) -> "list[str]":
    """裸 repo_key 的跨平台前缀候选集（D16/S25，抽象解）。

    候选集 = 全部平台卡 provider 前缀（含裸 key 本身），按"已有平台"派生，
    不再硬编码 gitcode/github 双前缀——新平台（gitee 等）配置即加入候选，
    check_repo_access / knowledge / chat 等跨平台解析统一走此函数。
    """
    if not base:
        return []
    # 请求上下文已指定平台（X-Repo-Key）→ 只认该平台，不再跨平台合并候选。
    # 注意：base 带前缀时（需求中心/自动化任务就是传「平台:owner/repo」）同样要收敛——
    # 旧实现会把裸部分按全部平台再展开，导致 GitHub 仓页面看到 GitCode 的需求单/任务。
    _ctx = current_request_provider(from_repo_key(base))
    if _ctx:
        return [base if ":" in base else f"{_ctx}:{base}"]
    cands = [base] if ":" not in base else [base]
    stripped = base.split(":", 1)[-1]
    # 候选集与目录兜底走同一入口（端口未绑定 / 端口返回空集都在
    # _catalog_providers 内收敛）；直接调端口会把空集漏成「只有裸键」，
    # 非默认前缀仓库随之在 check_repo_access 恒 403。
    providers = sorted(_catalog_providers())
    for p in sorted(providers):
        _rk = f"{p}:{stripped}"
        if _rk not in cands:
            cands.append(_rk)
    return cands


def repo_key_candidates_ci(base: str) -> "list[str]":
    """跨平台候选集 + 仓登记实际大小写候选（Issue #3397 读取侧统一入口）。

    请求路径可能全小写，而 `events`/`issue` 行的 `repo_key` 与历史会话 token 可能
    使用 VCS 实际大小写（`SongSpace/Flask-Blog`）。仅按请求原样派生候选会漏查存量
    行、403 拒放行；故在 `repo_key_candidates` 之外补入按登记反查到的**唯一**实际
    写法的候选。歧义（仅大小写不同的多仓）不合并——`resolve_repo_key_ci` 返回空串，
    候选集保持请求形态，由调用方按其语义处理。
    """
    cands = repo_key_candidates(base)
    if not cands:
        return []
    try:
        provider, _, bare = base.partition(":")
        if not bare:
            provider, bare = "gitcode", base
        resolved = resolve_repo_key_ci(to_repo_key(bare, provider))
    except Exception:
        resolved = ""
    if resolved:
        for _rk in repo_key_candidates(from_repo_key(resolved)):
            if _rk not in cands:
                cands.append(_rk)
    return cands


def repo_key_in_params(repo: str) -> "tuple[str, tuple[str, ...]]":
    """repo_key 候选集 IN 参数原子产物（S101/D76）：一次调用同时产出
    (占位符串, 参数元组)——占位符数与参数数由同一构造保证，杜绝
    36ca1cfb4 形态的"参数动态化、占位符半截工程"（两次独立调用之间
    卡缓存 TTL 失效重载可致数量漂移）。

    空候选集防御（恒假语义，非语法防御）：repo_key_candidates("") == []
    → 返回 ("NULL", ())——IN (NULL) 三值逻辑恒 UNKNOWN，不匹配任何行，
    优于 IN ('')（会误匹配 repo_key='' 的行）。注意与旧代码不等价：
    旧形态空集生成 IN () 语法炸；本 helper 恒假，逐批替换站点需带
    "空候选集不匹配任何行"用例。

    已知边界（记档不阻塞）：调用点仍需自行拼 `IN (` + _ph + `)` 与列名/
    表别名——这是灵活性（owner_id/repo_key/别名各异）与收敛度的折衷。

    用法：
        _ph, _args = repo_key_in_params(repo)
        f"... WHERE repo_key IN ({_ph})", _args
    """
    _cands = tuple(repo_key_candidates(repo))
    if not _cands:
        return "NULL", ()
    return ",".join("?" * len(_cands)), _cands


def issue_path_segment(provider: str) -> str:
    """Issue 网页路径段：GitLab 方言 `-/issues`，其余 `issues`（后端单一真源）。"""
    return "-/issues" if _dialect_of(provider) == "gitlab" else "issues"


def pr_path_segment(provider: str) -> str:
    """PR/MR 网页路径段：平台卡能力位优先，其次方言缺省（后端单一真源）。"""
    path = ""
    try:
        card = _vcs_cards.get_platform_card(provider)
        if card is not None:
            path = str(getattr(card, "pr_web_path", "") or "").strip().strip("/")
    except (KeyError, LookupError, RuntimeError, ValueError, TypeError) as exc:
        _log.warning("pr_web_path lookup degraded provider=%r: %s", provider, exc)
        path = ""
    if not path:
        path = "-/merge_requests" if _dialect_of(provider) == "gitlab" else "pull"
    return path


def issue_web_url(repo_key: str, issue_number) -> str:
    """issue 的平台 web 链接（D16/S26）：host/路径从平台卡方言派生，无平台分支。

    gitlab 方言路径为 /-/issues/<n>，github 系为 /issues/<n>。
    """
    provider, owner, repo = parse_repo_key(repo_key)
    host = _host_for_provider(provider)
    seg = issue_path_segment(provider)
    return f"{_scheme_for_provider(provider)}://{host}/{owner}/{repo}/{seg}/{issue_number}"


def normalize_scheme(value, default: str = "https") -> str:
    """归一平台协议值：仅接受 http/https，缺失或非法回退 default。"""
    s = str(value or "").strip().lower()
    return s if s in ("http", "https") else str(default or "https").strip().lower()


def pr_web_url(repo_key: str, pr_number) -> str:
    """PR 的平台 web 链接：host/scheme/路径均从平台卡派生（不按 provider 写死）。"""
    provider, owner, repo = parse_repo_key(repo_key)
    host = _host_for_provider(provider)
    path = pr_path_segment(provider)
    return f"{_scheme_for_provider(provider)}://{host}/{owner}/{repo}/{path}/{pr_number}"


def _scheme_for_provider(provider: str) -> str:
    try:
        card = _vcs_cards.get_platform_card(provider)
        if card is not None:
            scheme = normalize_scheme(getattr(card, "scheme", ""), "")
            if scheme:
                return scheme
    except (KeyError, LookupError, RuntimeError, ValueError, TypeError) as exc:
        _log.warning("repo_key scheme lookup degraded provider=%r: %s", provider, exc)
    return "https"


def _dialect_of(provider: str) -> str:
    try:
        card = _vcs_cards.get_platform_card(provider)
        if card is not None:
            return card.dialect
    except (KeyError, LookupError, RuntimeError, ValueError, TypeError) as exc:
        _log.warning("repo_key dialect lookup degraded provider=%r: %s", provider, exc)
    # D44/S65：方言回退=映射表（数据非分支）
    return _DIALECT_FALLBACK.get(provider or "", "github")


# D44/S65：无卡平台方言回退映射（存量双平台；新平台应有卡，不走此回退）
_DIALECT_FALLBACK = {"github": "github", "gitlab": "gitlab"}


def _host_for_provider(provider: str) -> str:
    """host 统一来源：平台卡（缺省回退存量双平台映射）。"""
    _legacy = {"gitcode": "gitcode.com", "github": "github.com", "gitlab": "gitlab.com"}
    if provider in _legacy:
        return _legacy[provider]
    try:
        card = _vcs_cards.get_platform_card(provider)
        if card is not None:
            return card.host
    except Exception:
        pass
    return "gitcode.com"


# ====== Issue #4091：A2A 目标仓解析失败错误码（单点定义）======
#
# 事故：A2A 跨仓派发在候选键全部不在 managed_repos 时仍 `defaulting to
# '<provider>:<account>/<repo>'`，把 bot 账号当仓库属主继续打上游 → 404 被
# `defer to downstream` 吞掉，交办静默丢失。错误码在此单点定义，路由、
# 事件终态与技能回执共用同一套字符串，禁止在调用点写字面量。
A2A_TARGET_NOT_MANAGED = "A2A_TARGET_NOT_MANAGED"
"""目标仓不在 managed_repos（或无可达性正向证据）→ 解析失败，禁止出站。"""

A2A_TARGET_ACCOUNT_OWNER = "A2A_TARGET_ACCOUNT_OWNER"
"""owner 段是 bot/账号名形态（如 grape_dev_bot）→ 不是仓库属主维度，禁止出站。"""

A2A_TARGET_INVALID_KEY = "A2A_TARGET_INVALID_KEY"
"""repo_key 形态非法（空键 / 缺 owner 或 repo / 含空白或 @）。"""

A2A_TARGET_INVALID_PROVIDER = "A2A_TARGET_INVALID_PROVIDER"
"""provider 前缀不在平台注册表内（含自建平台卡）。"""

A2A_TARGET_LOOKUP_FAILED = "A2A_MANAGED_LOOKUP_FAILED"
"""managed_repos 读口异常 → 视为未注册（fail-closed），需正向证据才放行。"""

A2A_UPSTREAM_NOT_FOUND = "A2A_UPSTREAM_NOT_FOUND"
"""上游平台明确 404（仓库/Issue 不存在）→ 硬失败并落事件终态。"""

A2A_UPSTREAM_FORBIDDEN = "A2A_UPSTREAM_FORBIDDEN"
"""上游平台明确 403（仓库存在但无权限）→ 硬失败并落事件终态。"""

A2A_UPSTREAM_UNREACHABLE = "A2A_UPSTREAM_UNREACHABLE"
"""上游网络/异常，无法判定可达性 → 硬失败并落事件终态。"""

A2A_ALREADY_TAKEN_OVER = "A2A_ALREADY_TAKEN_OVER"
"""Issue 正被人工接管 → 409 拒绝派发（保留原始幂等键，不建议改键重试）。"""

A2A_AGENT_NOT_IN_SCENE = "A2A_AGENT_NOT_IN_SCENE"
"""目标 Agent 不在当前场景流水线节点内 → 409 拒绝派发（勿改仓库键重试）。"""

A2A_GATE_DOWNSTREAM_RUNNING = "A2A_GATE_DOWNSTREAM_RUNNING"
"""下游同 Issue 事件仍在运行 → 派发门禁跳过（可 queue=true 排队）。"""

A2A_GATE_ACTIVE_DISPATCH = "A2A_GATE_ACTIVE_DISPATCH"
"""同 Issue+场景+Agent 已有活跃派发 → 派发门禁跳过。"""

A2A_GATE_DUPLICATE_KEY = "A2A_GATE_DUPLICATE_KEY"
"""幂等时间窗内重复键 → 派发门禁跳过。"""

A2A_TARGET_SCENE_NOT_FOUND = "A2A_TARGET_SCENE_NOT_FOUND"
"""跨流水线交办的目标场景不存在 → 跳过（调用方需修正 target_scene_id）。"""

A2A_TARGET_SCENE_NOT_IN_REPO = "A2A_TARGET_SCENE_NOT_IN_REPO"
"""跨流水线交办的目标场景未在本仓库应用（仅存在于官方市场模板/他仓）→ 409 拒绝。

与 A2A_TARGET_SCENE_NOT_FOUND 的区别：该 scene_id 在平台上能解析到（市场模板），
但在本仓库 devops_pipeline_scene 没有应用副本，派发侧会降级为 scene_missing。
交办必须在本仓库场景集合内闭环，禁止用模板名跨仓交办。
"""

A2A_TARGET_SCENE_MISSING_NODE = "A2A_TARGET_SCENE_MISSING_NODE"
"""跨流水线交办的目标场景未配置 target_node 节点 → 跳过（调用方需修正 target_node）。"""

A2A_MISSING_CROSS_PIPELINE_FIELDS = "A2A_MISSING_CROSS_PIPELINE_FIELDS"
"""跨流水线交办缺少必填 payload 字段（target_scene_id / target_node）→ 400。"""

A2A_ISSUE_SYNC_ALREADY_HANDED_OFF = "A2A_ISSUE_SYNC_ALREADY_HANDED_OFF"
"""Issue #7007：生命周期锚在本轮 TTL 内已绑定活跃/完成交棒事件 → 不重派。

与 ``duplicate_handoff``（目标场景已有前序交办在跑、前序终态后可重派）区分：
本码表示「同一 PR→Issue 的生命周期交棒已经发生」，需 ``force=true`` 显式重派，
不是等待前序完成的临时重复。
"""

A2A_GATE_DUPLICATE_FINGERPRINT = "A2A_GATE_DUPLICATE_FINGERPRINT"
"""Issue #4909：同 payload fingerprint 窗口内已派发 → 派发门禁跳过。"""

A2A_GATE_CROSS_CHANNEL_ACTIVE = "A2A_GATE_CROSS_CHANNEL_ACTIVE"
"""Issue #5119：同 Issue 同阶段已有 issue_updated/a2a 在跑 → 跨通道互斥跳过并复用。"""

A2A_TASK_CANCELLED = "A2A_TASK_CANCELLED"
"""Issue #5357：Issue 任务已被人工终止（task_status=cancelled）→ 拒绝派发并回填上下文。"""

A2A_TASK_FAILED = "A2A_TASK_FAILED"
"""Issue #5357：Issue 任务已失败（task_status=failed）→ 同族原因码，拒绝派发并回填上下文。"""

A2A_ISSUE_CLOSED = "A2A_ISSUE_CLOSED"
"""Issue #5260 / #5357：Issue 本身已关闭（issue_state=closed）→ 拒绝派发并返回恢复指引。"""

A2A_ISSUE_STATUS_DRIFT = "A2A_ISSUE_STATUS_DRIFT"
"""Issue #5990：平台终态与 VCS open 不一致（同步漂移）→ 拒绝派发但 force=true 可重发恢复。"""

A2A_ISSUE_TERMINAL_IGNORABLE = "A2A_ISSUE_TERMINAL_IGNORABLE"
"""Issue #6181：Issue 已进入不可恢复终态（真实关闭/提前关闭/invalid）→ 自动化可识别并忽略，
无需 fail-closed 重试；如需继续须人工 reopen。"""

A2A_GATE_ERROR_CODES = {
    "downstream_running": A2A_GATE_DOWNSTREAM_RUNNING,
    "active_dispatch": A2A_GATE_ACTIVE_DISPATCH,
    "duplicate_key": A2A_GATE_DUPLICATE_KEY,
    "duplicate_fingerprint": A2A_GATE_DUPLICATE_FINGERPRINT,
    "cross_channel_active": A2A_GATE_CROSS_CHANNEL_ACTIVE,
}
"""派发门禁 kind → 结构化错误码（禁止在调用点拼 ``A2A_GATE_{kind}``）。"""


def a2a_gate_error_code(kind: str) -> str:
    """派发门禁 kind → 结构化错误码；未知 kind 按同名派生，行为不回退。"""
    _kind = str(kind or "").strip().lower()
    return A2A_GATE_ERROR_CODES.get(_kind, f"A2A_GATE_{_kind.upper()}")


A2A_ERROR_CODES = (
    A2A_TARGET_NOT_MANAGED,
    A2A_TARGET_ACCOUNT_OWNER,
    A2A_TARGET_INVALID_KEY,
    A2A_TARGET_INVALID_PROVIDER,
    A2A_TARGET_LOOKUP_FAILED,
    A2A_UPSTREAM_NOT_FOUND,
    A2A_UPSTREAM_FORBIDDEN,
    A2A_UPSTREAM_UNREACHABLE,
    A2A_ALREADY_TAKEN_OVER,
    A2A_AGENT_NOT_IN_SCENE,
    A2A_GATE_DOWNSTREAM_RUNNING,
    A2A_GATE_ACTIVE_DISPATCH,
    A2A_GATE_DUPLICATE_KEY,
    A2A_TARGET_SCENE_NOT_FOUND,
    A2A_TARGET_SCENE_NOT_IN_REPO,
    A2A_TARGET_SCENE_MISSING_NODE,
    A2A_MISSING_CROSS_PIPELINE_FIELDS,
    A2A_ISSUE_SYNC_ALREADY_HANDED_OFF,
    A2A_GATE_DUPLICATE_FINGERPRINT,
    A2A_GATE_CROSS_CHANNEL_ACTIVE,
    A2A_TASK_CANCELLED,
    A2A_TASK_FAILED,
    A2A_ISSUE_CLOSED,
    A2A_ISSUE_STATUS_DRIFT,
    A2A_ISSUE_TERMINAL_IGNORABLE,
)
"""全部 A2A 目标仓/门禁错误码（事件终态 / 响应 detail 的唯一枚举）。"""


def outbound_repo_key_error(repo_key: str, account_names=(), *,
                            skip_provider_check: bool = False,
                            skip_account_check: bool = False) -> str:
    """Issue #4091：出站前 owner/repo 硬校验（返回空串=通过，否则错误码）。

    校验项（Spec「出站前 owner/repo 硬校验」）：
    ① 非空且能拆出 owner + repo 两段；
    ② provider 前缀在平台注册表内（`provider_prefixes()`，数据驱动）；
    ③ 不含空白 / owner 不含 `@`（Git 账号形态的明显残留）；
    ④ owner **不得**是账号名（`account_names`：managed_repos.bot_username +
       全局 bot 名单）——账号名不是仓库属主维度，回退即事故路径。

    `account_names` 由调用方注入（kernel 不读 managed_repos，保持无 DB 依赖）。
    ``skip_provider_check`` 由调用方在「键已由 managed_repos / 可达性补录背书」时
    置 True（Issue #4091 审查 Required）：provider 白名单依赖运行时平台卡枚举，
    枚举退化（老 worker 无 ``configs/platforms``）不得把已注册的 gitee/github 仓
    判成非法前缀——注册表命中本身就是比运行时枚举更强的证据。

    ``skip_account_check``（Issue #5466）：由调用方在「键已由注册表证据背书」时
    置 True，跳过第 ④ 项账号名启发式。注册仓允许 ``managed_repos.bot_username``
    与仓库 owner 相同的「自有账号既当属主又当 bot」部署形态；该启发式原意只为
    拦截未注册/derived 键把账号名猜成属主的事故路径。默认 False，保持纯函数
    「会拒账号名属主」的原语义，未注册键仍按既有语义拒绝。
    """
    key = str(repo_key or "").strip()
    if not key:
        return A2A_TARGET_INVALID_KEY
    if any(ch.isspace() for ch in key):
        return A2A_TARGET_INVALID_KEY
    provider, owner, repo = parse_repo_key(key)
    if not owner or not repo:
        return A2A_TARGET_INVALID_KEY
    if "@" in owner:
        return A2A_TARGET_INVALID_KEY
    if not skip_provider_check and provider not in provider_prefixes():
        return A2A_TARGET_INVALID_PROVIDER
    names = {str(n).strip().lower() for n in (account_names or ()) if str(n).strip()}
    if not skip_account_check and owner.strip().lower() in names:
        return A2A_TARGET_ACCOUNT_OWNER
    return ""
