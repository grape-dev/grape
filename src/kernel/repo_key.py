
import contextvars
import logging
import threading

from src.kernel.ports import vcs_cards as _vcs_cards

_log = logging.getLogger("devops-bot")


_REQUEST_REPO_KEY: contextvars.ContextVar = contextvars.ContextVar(
    "grape_request_repo_key", default="")


def set_request_repo_key(repo_key: str):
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
    _rk = _REQUEST_REPO_KEY.get() or ""
    if ":" not in _rk:
        return ""
    _prov, _bare = _rk.split(":", 1)
    if owner_repo and _bare.strip().lower() != str(owner_repo).strip().lower():
        return ""
    return _prov


def to_repo_key(owner_repo: str, provider: str = "") -> str:
    if not owner_repo:
        return ""
    if ":" in owner_repo:
        return owner_repo
    _p = provider or current_request_provider(owner_repo) or "gitcode"
    return f"{_p}:{owner_repo}"


def bare_matches(bound_repo_key: str, repo: str) -> bool:
    if not bound_repo_key or not repo or ":" in repo:
        return False
    return repo.strip().lower() == from_repo_key(bound_repo_key).strip().lower()


def from_repo_key(repo_key: str) -> str:
    if not repo_key:
        return ""
    return repo_key.split(":", 1)[-1] if ":" in repo_key else repo_key


def _namespace_provider(provider: str) -> bool:
    if not provider:
        return False
    try:
        card = _vcs_cards.get_platform_card(provider)
    except Exception:
        return False
    return bool(card is not None and getattr(card, "dialect", "") == "gitlab")


def provider_for_repo(owner_repo: str = "", repo_key: str = "") -> str:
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
    provider, owner, slug = parse_repo_key(str(row.get("repo_key") or ""))
    full_name = str(row.get("full_name") or "").strip()
    if "/" in full_name:
        full_owner, _, full_slug = full_name.rpartition("/")
        if full_owner and full_slug:
            return provider, full_owner, full_slug
    return provider, owner or "", slug or ""


def split_owner_repo(owner_repo: str) -> tuple[str, str]:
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
    s = (repo_key or "").strip()
    if not s:
        return ""
    provider, sep, rest = s.partition(":")
    if not sep or "/" not in rest:
        return f"{provider.lower()}:{rest}" if sep else s
    owner, _, repo = rest.partition("/")
    return f"{provider.lower()}:{owner}/{repo}"


def repo_key_casefold(repo_key: str) -> str:
    return canonical_repo_key(repo_key).casefold()


def same_repo_key(left: str, right: str) -> bool:
    if not left or not right:
        return False
    return repo_key_casefold(left) == repo_key_casefold(right)


def repo_key_claim_fold(value: str) -> str:
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch
                   for ch in str(value or ""))


def _managed_repo_keys_ci(key: str) -> "set[str]":
    return _managed_repo_keys_ci_many([key])


def _managed_repo_keys_ci_many(keys) -> "set[str]":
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
    key = canonical_repo_key(repo_key)
    if not key or ":" not in key:
        return set()
    return _managed_repo_keys_ci(key)


def resolve_repo_key_ci(repo_key: str) -> str:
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
    key = canonical_repo_key(repo_key)
    if not key:
        return ""
    resolved = resolve_repo_key_ci(key)
    return resolved or key


def canonicalize_repo_full_name(owner_repo: str, provider: str = "gitcode") -> str:
    key = canonicalize_repo_key(to_repo_key(owner_repo, provider))
    return from_repo_key(key)


def _catalog_providers() -> set[str]:
    try:
        providers = {str(p).lower() for p in _vcs_cards.list_vcs_platforms() if p}
    except Exception:
        providers = set()
    return providers or _catalog_providers_from_dir()


def _repo_root_dir() -> str:
    import os as _os
    env_dir = _os.environ.get("GRAPE_CONFIG_DIR", "").strip()
    if env_dir:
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
    return _catalog_providers() | {"gitcode"}


def strip_provider_prefix(owner: str) -> str:
    s = str(owner or "")
    low = s.lower()
    for p in _catalog_providers():
        if low.startswith(f"{p}:"):
            return s[len(p) + 1:]
    return s


REPO_IDENTITY_ERR_INVALID = "INVALID_REPO_FULL_NAME"
REPO_IDENTITY_ERR_OWNER_IS_BOT = "REPO_OWNER_IS_BOT"
REPO_IDENTITY_ERR_OWNER_RESERVED = "REPO_IDENTITY_RESERVED_WORD"

_RESERVED_OWNER_SEGMENTS = frozenset({
    "repos", "issues", "pulls", "api", "v5", "user", "orgs",
    "search", "commits", "branches", "milestones", "projects",
})

REPO_IDENTITY_SOURCE_INVOKED = "invoked"
REPO_IDENTITY_SOURCE_FALLBACK = "fallback"


def _identity_warn(msg: str) -> None:
    try:
        from src.kernel.config import log as _cfg_log
        _cfg_log.warning(msg)
    except Exception:
        pass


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
    with _identity_fallback_deduper_lock:
        if _identity_fallback_deduper is not None:
            _identity_fallback_deduper.reset()


def _warn_identity_fallback(repository: str, repo_key: str) -> None:
    decision = _get_identity_fallback_deduper().note(f"{repository!r}\x1f{repo_key!r}")
    if not decision.emit_full:
        return
    _suffix = (f" ({decision.folded} repeats in previous window)"
               if decision.folded else "")
    _identity_warn(f"derive_repo_identity: REPO_FULL_NAME missing/invalid "
                   f"(repository={repository!r}), fallback to repo_key={repo_key!r}"
                   f"{_suffix}")


def _metric_provider(provider: str) -> str:
    p = str(provider or "").strip().lower()
    if not p:
        return "gitcode"
    try:
        allowed = provider_prefixes()
    except Exception:
        allowed = {"gitcode"}
    return p if p in allowed else "other"


def _identity_provider(repository: str = "", repo_key: str = "") -> str:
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
    if not segment or "/" not in segment:
        return "", ""
    _prov, owner, name = parse_repo_key(f"{provider or 'gitcode'}:{segment}")
    return owner, name


def _resolve_identity(repository: str = "", repo_key: str = "", bot_accounts=()) -> dict:
    provider = _identity_provider(repository, repo_key)
    _cand_repository = from_repo_key((repository or "").strip())
    owner, name = _split_owner_name(_cand_repository, provider)
    source = REPO_IDENTITY_SOURCE_INVOKED if (owner and name) else ""
    if owner and name:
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
    res = _resolve_identity(repository, repo_key)
    return res["full_name"], res["owner"], res["name"]


def is_repo_full_name_form(value: str, provider: str = "") -> bool:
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
    changed = []
    for key, value in zip(REPO_IDENTITY_ENV_KEYS, (full_name, owner, name)):
        if str(env.get(key) or "").strip() != value:
            env[key] = value
            changed.append(key)
    return changed


def enforce_repo_identity_env(env: dict, repo_key: str = "") -> list:
    if not isinstance(env, dict):
        return []
    full = (env.get("REPO_FULL_NAME") or "").strip()
    rk = (repo_key or env.get("REPO_KEY") or "").strip()
    if not full and (not rk or rk.startswith("chat:")):
        return []
    try:
        canonical_full, owner, name = derive_repo_identity(full, rk)
    except Exception:
        return []
    if not canonical_full or not owner or not name:
        return []
    return write_repo_identity_env(env, canonical_full, owner, name)


def _bot_entry_blocks_owner(entry, low_owner: str, owner_id: str = "",
                            owner_owns_repo: "bool | None" = None) -> bool:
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
    o = str(owner or "").strip()
    _provider_hint = provider
    if not _provider_hint and ":" in o:
        _provider_hint = o.partition(":")[0].strip().lower()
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
    return _resolve_identity(repository, repo_key)["source"]


def resolve_repo_identity(repository: str = "", repo_key: str = "", bot_accounts=()) -> dict:
    return _resolve_identity(repository, repo_key, bot_accounts)


def workspace_repo_dir(repo_key: str) -> str:
    import os
    from src.kernel.config import WORKSPACE_DIR
    provider, owner, repo = parse_repo_key(repo_key)
    return os.path.join(WORKSPACE_DIR, provider or "gitcode", owner, repo)


def knowledge_obs_prefix(repo_key: str) -> str:
    provider, owner, repo = parse_repo_key(repo_key)
    return f"knowledge/{provider or 'gitcode'}/{owner}/{repo}"


def um_column_for_provider(provider: str) -> str:
    return _UM_PROVIDER_COLUMNS.get(provider or "", "")


_UM_PROVIDER_COLUMNS = {"gitcode": "gitcode_user", "github": "github_login"}

_UM_LOGIN_IS_ACCOUNT = {"gitcode"}


def um_login_is_grape_account(provider: str) -> bool:
    return (provider or "") in _UM_LOGIN_IS_ACCOUNT


def um_column_for_repo(repo_key: str) -> str:
    provider, _, _ = parse_repo_key(repo_key)
    return um_column_for_provider(provider)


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
BASELINE_NAME_FALLBACK = "项目基线分析"
BASELINE_DESC_FALLBACK = "VOD 基线分析自动生成"


def repo_key_candidates(base: str) -> "list[str]":
    if not base:
        return []
    _ctx = current_request_provider(from_repo_key(base))
    if _ctx:
        return [base if ":" in base else f"{_ctx}:{base}"]
    cands = [base] if ":" not in base else [base]
    stripped = base.split(":", 1)[-1]
    providers = sorted(_catalog_providers())
    for p in sorted(providers):
        _rk = f"{p}:{stripped}"
        if _rk not in cands:
            cands.append(_rk)
    return cands


def repo_key_candidates_ci(base: str) -> "list[str]":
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
    _cands = tuple(repo_key_candidates(repo))
    if not _cands:
        return "NULL", ()
    return ",".join("?" * len(_cands)), _cands


def issue_path_segment(provider: str) -> str:
    return "-/issues" if _dialect_of(provider) == "gitlab" else "issues"


def pr_path_segment(provider: str) -> str:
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
    provider, owner, repo = parse_repo_key(repo_key)
    host = _host_for_provider(provider)
    seg = issue_path_segment(provider)
    return f"{_scheme_for_provider(provider)}://{host}/{owner}/{repo}/{seg}/{issue_number}"


def normalize_scheme(value, default: str = "https") -> str:
    s = str(value or "").strip().lower()
    return s if s in ("http", "https") else str(default or "https").strip().lower()


def pr_web_url(repo_key: str, pr_number) -> str:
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
    return _DIALECT_FALLBACK.get(provider or "", "github")


_DIALECT_FALLBACK = {"github": "github", "gitlab": "gitlab"}


def _host_for_provider(provider: str) -> str:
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
