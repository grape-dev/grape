

from abc import ABC, abstractmethod

from src.kernel.config import log
from src.kernel.hook_lookup import CONFIG_URL_FIELD, hook_url, pick_hook_id
from src.kernel.ports import accounts as _accounts
from src.kernel.ports import im as _im
from src.kernel.ports import repos as _repos
from src.kernel.ports import tokens as _tokens
from src.kernel.ports import vcs_cards as _vcs_cards
from src.kernel.token_resolver import _audit_source


_PER_PAGE = 100
_MAX_LIST_PAGES = 20
_MAX_LIST_PAGES_WARN = (
    "vcs list pagination hit the {pages}-page cap ({rows} rows): result truncated, "
    "raise the cap or add search-based paging if this account really has more")

class VCSHTTPError(RuntimeError):

    def __init__(self, provider: str, method: str, path: str, status_code: int,
                 detail: str = ""):
        self.provider = str(provider or "")
        self.method = str(method or "")
        self.path = str(path or "")
        self.status_code = int(status_code or 0)
        self.detail = str(detail or "")
        msg = f"{self.provider} API {self.method} {self.path} failed ({self.status_code})"
        if self.detail:
            msg = f"{msg}: {self.detail}"
        super().__init__(msg)


def structured_http_status(exc: Exception) -> int:
    """Extract a structured HTTP/upstream status from an exception chain."""
    seen: set[int] = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        for attr in ("status_code", "upstream_status", "http_status", "code"):
            raw = getattr(cur, attr, None)
            try:
                code = int(raw)
            except (TypeError, ValueError):
                continue
            if 100 <= code <= 599:
                return code
        resp = getattr(cur, "response", None)
        if resp is not None:
            try:
                code = int(getattr(resp, "status_code", 0) or 0)
            except (TypeError, ValueError):
                code = 0
            if 100 <= code <= 599:
                return code
        cur = (getattr(cur, "cause", None) or getattr(cur, "err", None)
               or getattr(cur, "__cause__", None)
               or getattr(cur, "__context__", None))
    return 0


def _owner_fallback_allowed(provider_name: str) -> bool:
    try:
        from src.kernel.token_resolver import agent_credential_requires_bot
        return not agent_credential_requires_bot(provider_name)
    except Exception:
        return False


def _audit_owner_identity_fallback(repo_key: str, provider_name: str, owner: str) -> None:
    import logging as _logging
    _logging.getLogger("base").warning(
        "owner_identity_fallback repo=%s provider=%s owner=%s "
        "credential_level=user agent_identity=owner",
        repo_key, provider_name, owner)
    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repo_agent_identity_fallback", detail={
            "repo_key": repo_key, "provider": provider_name, "owner": owner,
            "credential_level": "user", "agent_identity": "owner",
            "reason": "owner_identity_token_fallback"})
    except Exception as e:
        _logging.getLogger("base").warning(
            "owner identity fallback audit failed repo=%s provider=%s: %s",
            repo_key, provider_name, e)



class TokenCapability(ABC):

    @property
    @abstractmethod
    def provider_name(self) -> str:
        pass

    @abstractmethod
    def verify_token(self, token: str) -> dict:
        pass

    @abstractmethod
    def get_user_login(self, token: str) -> str:
        pass

    def token_expiry(self, token: str) -> dict:
        return {}

    def revoke_token(self, token: str) -> bool:
        return False

    @abstractmethod
    def token_storage_field(self) -> str:
        pass

    @abstractmethod
    def webhook_token_field(self) -> str:
        pass

    @abstractmethod
    def session_token_field(self) -> str:
        pass

    @abstractmethod
    def global_bot_meta_key(self) -> str:
        pass

    @abstractmethod
    def global_bot_status_meta_key(self) -> str:
        pass

    @abstractmethod
    def pat_create_url(self) -> str:
        pass

    @abstractmethod
    def fetch_user_token(self, username: str, user_id: str) -> str:
        pass

    def resolve_repo_token(self, repo_key: str) -> str:
        from src.kernel.token_resolver import TokenResolver
        return TokenResolver(self).get_token(repo_key) or ""

def admin_probe_status_result(status: int, *, role: str = "",
                             access_level: int = 0,
                             reason: str = "") -> dict:
    code = int(status or 0)
    if code == 429:
        return {"state": "unknown", "role": role, "access_level": access_level,
                "reason": "rate_limited", "upstream_status": code}
    if code == 401:
        return {"state": "denied", "role": role, "access_level": access_level,
                "reason": "credential_rejected", "upstream_status": code}
    if code in (403, 404):
        return {"state": "denied", "role": role, "access_level": access_level,
                "reason": "upstream_denied", "upstream_status": code}
    return {"state": "unknown", "role": role, "access_level": access_level,
            "reason": reason or "upstream_error",
            "upstream_status": code}


class RepoCapability(ABC):

    supports_fetch_archive: bool = False
    supports_permission_probe: bool = False
    permission_probe_returns_role_dict: bool = False
    supports_assignee_member_check: bool = False
    host_roles: frozenset[str] = frozenset({"admin", "owner"})
    admin_roles: frozenset[str] = frozenset({"admin", "owner"})

    def role_allows_host(self, role: str) -> bool:
        return str(role or "").strip().lower() in self.host_roles

    def role_allows_admin(self, role: str) -> bool:
        return str(role or "").strip().lower() in self.admin_roles

    def fetch_archive(self, owner: str, repo: str, branch: str = "",
                      token: str = "") -> dict:
        return {"ok": False, "unsupported": True,
                "error": f"该平台暂不支持来源归档读取: {self.provider_name}"}

    def set_default_branch(self, api_token: str, owner: str, repo: str,
                           branch: str) -> bool:
        return False

    def token_login_status(self, token: str) -> dict:
        return {"status": 0, "login": ""}

    def create_repo(self, api_token: str, name: str, description: str = "",
                    private: bool = False, owner: str = "", path: str = "") -> dict:
        return {"error": f"create_repo unsupported for {self.provider_name}"}

    @abstractmethod
    def add_collaborator(self, api_token: str, owner: str, repo: str,
                         username: str, permission: str = "") -> tuple[bool, str]:
        """统一返回 (ok, detail)；失败时 detail 为脱敏上游错误。"""
        pass

    @abstractmethod
    def remove_collaborator(self, api_token: str, owner: str, repo: str,
                            username: str) -> bool:
        pass

    def accept_collaborator_invite(self, bot_token: str, owner: str, repo: str) -> bool:

        return True

    def get_collaborator_permission(self, api_token: str, owner: str,
                                    repo: str, username: str) -> "dict | str | None":
        return None

    def _upstream_admin_common(self, api_token, owner, username) -> dict | None:
        if not api_token:
            return {"state": "unknown", "role": "", "access_level": 0,
                    "reason": "no_credential", "upstream_status": 0}
        if username and owner and str(username).lower() == str(owner).lower():
            return {"state": "allowed", "role": "owner", "access_level": 50,
                    "reason": "repo_owner", "upstream_status": 200}
        return None

    def is_upstream_repo_admin(self, api_token: str, owner: str,
                               repo: str, username: str) -> dict:
        pre = self._upstream_admin_common(api_token, owner, username)
        if pre is not None:
            return pre
        return {"state": "unknown", "role": "", "access_level": 0,
                "reason": "unsupported"}

    def list_collaborators(self, api_token: str, owner: str,
                           repo: str) -> "list[dict]":
        return []

    def list_namespace_repos(self, api_token: str, owner: str, page: int = 1,
                             per_page: int = 100) -> dict:
        return {"error": "unsupported_provider"}

    def normalize_created_repo(self, raw: dict) -> dict:
        from src.kernel.vcs.repo_ref import normalize_repo_payload

        return normalize_repo_payload(self.provider_name, raw, getattr(self._card, "dialect", ""))

class WebhookCapability(ABC):

    @abstractmethod
    def setup_webhook(self, api_token: str, owner: str, repo: str,
                      webhook_url: str, webhook_secret: str) -> int:
        pass

    @abstractmethod
    def remove_webhook(self, api_token: str, owner: str, repo: str,
                       hook_id: str) -> bool:
        pass

class NamespaceCapability(ABC):

    def list_create_spaces(self, api_token: str) -> "list[dict]":
        return []
    def resolve_namespace(self, api_token: str, owner: str) -> "dict | None":
        return None



class VCSProvider(TokenCapability, RepoCapability, WebhookCapability, NamespaceCapability):
    pass


class GenericVcsProvider(VCSProvider):

    collaborator_family = ""

    def __init__(self, card):
        self._card = card

    @property
    def provider_name(self) -> str:
        return self._card.provider

    def _http_with_headers(self, method: str, path: str, token: str,
                           data: dict | None = None, form: bool = False,
                           ) -> "tuple[dict, dict]":
        import json as _json
        import urllib.request
        import urllib.error
        url = f"{self._card.api_base}{path}"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._card.api_auth == "query_token":
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}access_token={token}"
        elif self._card.api_auth == "private_token":
            headers["PRIVATE-TOKEN"] = token
        elif self._card.api_auth == "basic_pat":
            # HTTP Basic，用户名位留空：Azure DevOps 的 PAT 与 Bitbucket 的 app password
            # 都是 base64("<空用户名>:<凭据>") 这个形态（ADO 文档直接写 "Basic base64(:PAT)"）。
            # 用户名一旦非空，上游会按"真实账号+密码"解析而不是按令牌解析，所以这里刻意不填。
            import base64 as _b64
            headers["Authorization"] = "Basic " + _b64.b64encode(
                f":{token}".encode("utf-8")).decode("ascii")
        else:
            headers["Authorization"] = f"Bearer {token}"
        if form and data:
            import urllib.parse as _up
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = _up.urlencode(data).encode()
        else:
            body = _json.dumps(data).encode() if data else None
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        import time as _time
        _t0 = _time.monotonic()
        _log_path = path.split("?")[0]
        try:
            from src.kernel.upstream_http import open_with_policy as _open_policy
            with _open_policy(
                    req, timeout=30,
                    ca_bundle=str(getattr(self._card, "ca_bundle", "") or ""),
                    allow_redirects=self._card.dialect != "gitlab",
            ) as resp:
                _payload = _json.loads(resp.read().decode("utf-8"))
                log.info(f"vcs upstream {self._card.provider} {method} "
                         f"{self._card.api_base}{_log_path} -> {getattr(resp, 'status', 200)} "
                         f"{( _time.monotonic() - _t0) * 1000:.0f}ms")
                return _payload, dict(getattr(resp, "headers", {}) or {})
        except urllib.error.HTTPError as e:
            try:
                _detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                _detail = ""
            log.warning(f"vcs upstream {self._card.provider} {method} "
                        f"{self._card.api_base}{_log_path} -> {e.code} "
                        f"{( _time.monotonic() - _t0) * 1000:.0f}ms")
            if int(getattr(e, "code", 0) or 0) == 401:
                from src.kernel.credential_errors import RepoCredentialRejectedError
                raise RepoCredentialRejectedError(
                    provider=self._card.provider,
                    endpoint=f"{self._card.api_base}{_log_path}",
                    upstream=(str(getattr(e, "msg", "") or "") or "Bad credentials"),
                ) from e
            raise VCSHTTPError(
                self._card.name, method, path, int(getattr(e, "code", 0) or 0),
                (f"{e}" + (f" | {_detail}" if _detail else ""))) from e

    def _http(self, method: str, path: str, token: str, data: dict | None = None,
              form: bool = False) -> dict:
        return self._http_with_headers(method, path, token, data=data, form=form)[0]

    def verify_token_with_headers(self, token: str) -> "tuple[dict, dict]":
        info, headers = self._http_with_headers("GET", "/user", token)
        if not isinstance(info, dict) or not info:
            raise RuntimeError(f"{self._card.name} token verify: empty user info")
        return info, headers

    def verify_token(self, token: str) -> dict:
        return self.verify_token_with_headers(token)[0]

    def resolve_repo_token(self, repo_key: str) -> str:
        from src.kernel.token_resolver import TokenResolver
        token = TokenResolver(self).get_token(repo_key)
        if token:
            return token
        if not getattr(self._card, "owner_identity_token_fallback", False):
            return ""
        if not _owner_fallback_allowed(self.provider_name):
            return ""
        try:
            from src.kernel.repo_key import to_repo_key, parse_repo_key
            _rk = to_repo_key(repo_key, provider=self.provider_name)
            if not _rk:
                return ""
            _p, owner, _name = parse_repo_key(_rk)
            _tok = self.fetch_owner_identity_token(owner)
            if _tok:
                _audit_owner_identity_fallback(repo_key, self.provider_name, owner)
            return _tok
        except Exception as e:
            log.warning(f"resolve_repo_token fallback failed (provider={self.provider_name}, "
                        f"repo_key={repo_key}): {e}")
        return ""

    def fetch_owner_identity_token(self, owner: str) -> str:
        if not owner:
            return ""
        try:
            acc = _accounts.get_grape_account_by_username(owner)
            if acc:
                for ident in _accounts.get_user_identities_with_tokens(acc["id"], strict=True):
                    if ident.get("provider") == self.provider_name and ident.get("access_token"):
                        return ident["access_token"]
        except Exception as e:
            log.warning(f"fetch_owner_identity_token failed "
                        f"(credential_unavailable: mgmt_read_failed, "
                        f"provider={self.provider_name}, owner={owner}): {e}")
        return ""

    def get_user_login(self, token: str) -> str:
        return str(self.verify_token(token).get("login", ""))

    def add_collaborator(self, api_token, owner, repo, username, permission="maintainer") -> tuple[bool, str]:
        self.last_add_error = ""
        self.last_add_status = 0
        try:
            self._http("PUT", f"/repos/{owner}/{repo}/collaborators/{username}", api_token,
                       {"permission": permission})
            return True, ""
        except Exception as exc:
            self.last_add_error = str(exc)
            self.last_add_status = structured_http_status(exc)
            return False, self.last_add_error

    def remove_collaborator(self, api_token, owner, repo, username):
        try:
            self._http("DELETE", f"/repos/{owner}/{repo}/collaborators/{username}", api_token)
            return True
        except Exception:
            return False

    def accept_collaborator_invite(self, bot_token, owner, repo) -> bool:
        return True

    def create_repo(self, api_token, name, description="", private=False,
                    owner="", path="", auto_init: bool = False,
                    default_branch: str = "") -> dict:
        form = self._card.api_auth == "query_token"

        # 表单编码里布尔只能写成字符串（urlencode(True) 得到 "True"，上游只认 "true"），
        # 而 JSON 体必须发真布尔：Gitea 这类 Go 后端遇到 "true" 字符串会直接 422
        # （cannot unmarshal string into Go struct field .private of type bool）。
        # 四个存量平台都各自覆写了 create_repo，这里是纯卡平台（Gitea 等）的唯一路径。
        def _bool(value: bool):
            return ("true" if value else "false") if form else bool(value)

        data = {"name": name, "description": description or "",
                "private": _bool(private)}
        if auto_init:
            data["auto_init"] = _bool(True)
            if default_branch:
                data["default_branch"] = default_branch
        if path:
            data["path"] = path
        endpoint = f"/orgs/{owner}/repos" if owner else "/user/repos"
        return self._http("POST", endpoint, api_token, data, form=form)

    def find_existing_webhook(self, api_token, owner, repo, webhook_url):
        hooks = self._http("GET", f"/repos/{owner}/{repo}/hooks?per_page=100", api_token)
        return pick_hook_id(
            hooks,
            lambda h: (hook_url(h) == webhook_url
                       or hook_url(h, CONFIG_URL_FIELD) == webhook_url),
            label="find_existing_webhook", owner=owner, repo=repo)

    def fetch_repos_with_role_with_status(self, api_token) -> "tuple[list[dict], dict]":
        """带状态版本的仓库列表拉取（Issue #7871）。

        默认平台没有组织补拉阶段 → ``degraded`` 恒为 False；有降级语义的平台
        （GitCode）覆写。调用方仍可用原 ``fetch_repos_with_role(api_token)``。
        """
        return self.fetch_repos_with_role(api_token), {
            "degraded": False, "reasons": []}

    def fetch_repos_with_role(self, api_token) -> "list[dict]":
        out, page = [], 1
        _my_login = ""
        try:
            _my_login = self.get_user_login(api_token)
        except Exception as e:
            log.warning(f"fetch_repos_with_role: owner login fetch failed "
                        f"(fallback to permissions-only): {e}")
        while page <= _MAX_LIST_PAGES:
            batch = self._http("GET", f"/user/repos?per_page={_PER_PAGE}&page={page}", api_token)
            if not isinstance(batch, list) or not batch:
                break
            for r in batch:
                if not isinstance(r, dict):
                    continue
                perms = r.get("permissions") or {}
                _owner = (r.get("owner") or {}).get("login", "") if isinstance(r.get("owner"), dict) else ""
                if not _owner:
                    _ns = r.get("namespace")
                    if isinstance(_ns, dict):
                        _owner = _ns.get("path") or _ns.get("name") or ""
                _full = r.get("full_name") or ""
                if not _owner and "/" in _full:
                    _owner = _full.split("/", 1)[0]
                if not _full and _owner and r.get("name"):
                    _full = f"{_owner}/{r.get('name')}"
                _is_admin = bool(perms.get("admin")) or (
                    bool(_my_login) and _owner == _my_login)
                out.append({
                    "full_name": _full,
                    "owner": _owner,
                    "name": r.get("name") or "",
                    "is_admin": _is_admin,
                    "html_url": r.get("html_url") or "",
                    "created_at": (r.get("created_at") or r.get("created_on")
                                   or r.get("created") or ""),
                })
            if len(batch) < _PER_PAGE:
                break
            page += 1
        if page > _MAX_LIST_PAGES:
            log.warning(_MAX_LIST_PAGES_WARN.format(pages=_MAX_LIST_PAGES, rows=len(out)))
        return out

    def get_collaborator_permission(self, api_token, owner, repo, username) -> "dict | str | None":
        return None

    def list_collaborators(self, api_token, owner, repo) -> "list[dict]":
        out, page = [], 1
        while page <= _MAX_LIST_PAGES:
            batch = self._http("GET",
                f"/repos/{owner}/{repo}/collaborators?per_page={_PER_PAGE}&page={page}", api_token)
            if not isinstance(batch, list) or not batch:
                break
            for c in batch:
                if isinstance(c, dict):
                    out.append(c)
            if len(batch) < _PER_PAGE:
                break
            page += 1
        if page > _MAX_LIST_PAGES:
            log.warning(_MAX_LIST_PAGES_WARN.format(pages=_MAX_LIST_PAGES, rows=len(out)))
        return out

    def setup_webhook(self, api_token, owner, repo, webhook_url, webhook_secret=""):
        _body = {
            "url": webhook_url, "secret": webhook_secret,
            "events": ["push", "issues", "issue_comment", "pull_request"],
        }
        if getattr(self._card, "api_auth", "") == "query_token":
            _body = {
                "url": webhook_url,
                "password": webhook_secret,
                "push_events": True,
                "issues_events": True,
                "merge_requests_events": True,
                "note_events": True,
                "tag_push_events": True,
                "build_events": True,
                "project_events": True,
                "wiki_events": True,
                "release_events": True,
            }
        elif getattr(self._card, "webhook_create_form", "") == "gitea":
            # Gitea 的建钩子端点与 GitHub 同路径，但 body 要 type 而非 name
            # （缺 type 整条 422，Gitea 用它区分 gitea / slack / discord 等目标）。
            _body = {
                "type": "gitea",
                "active": True,
                "events": ["push", "issues", "issue_comment", "pull_request",
                           "create", "release"],
                "config": {"url": webhook_url, "content_type": "json",
                           "secret": webhook_secret},
            }
        resp = self._http("POST", f"/repos/{owner}/{repo}/hooks", api_token, _body)
        return int(resp.get("id", 0) or 0)

    def setup_repo_webhook(self, bot_token, owner, repo, webhook_url, webhook_secret=""):
        secret = webhook_secret or self._require_rebuild_secret()
        return self.setup_webhook(bot_token, owner, repo, webhook_url,
                                  webhook_secret=secret)

    @staticmethod
    def _require_rebuild_secret() -> str:
        raise RuntimeError(
            "setup_repo_webhook: webhook_secret 为空（禁止用访问凭据充当 hook password；"
            "调用方须生成仓库级随机密钥并落库）")

    def remove_webhook(self, api_token, owner, repo, hook_id):
        try:
            self._http("DELETE", f"/repos/{owner}/{repo}/hooks/{hook_id}", api_token)
            return True
        except Exception:
            return False

    def token_storage_field(self) -> str:
        return self._card.token_storage_field

    def webhook_token_field(self) -> str:
        return self._card.webhook_token_field

    def session_token_field(self) -> str:
        return self._card.session_token_field

    def global_bot_meta_key(self) -> str:
        return self._card.global_bot_meta_key

    def global_bot_status_meta_key(self) -> str:
        return self._card.global_bot_status_meta_key

    def pat_create_url(self) -> str:
        return self._card.pat_create_url

    def fetch_user_token(self, username: str, user_id: str) -> str:
        provider = self._card.provider
        try:
            cfg = _tokens.get_credential(user_id, provider, kind="pat") or {}
            pat_token = str(cfg.get("token", "") or "")
        except Exception:
            pat_token = ""
        from src.api.deps import get_user_token_for
        oauth_token = get_user_token_for(username, user_id=user_id, provider=provider) or ""

        if pat_token:
            log.info(f"fetch_user_token hit: provider={provider} level=pat")
            _audit_source(user_id, provider, "pat")
            return pat_token
        if oauth_token:
            log.info(f"fetch_user_token hit: provider={provider} level=oauth (pat miss)")
            _audit_source(user_id, provider, "oauth")
            return oauth_token
        return ""


def _platform_card(provider: str):
    try:
        return _vcs_cards.get_platform_card(provider)
    except Exception:
        return None


def _require_card(provider: str):
    from src.kernel.ports._base import PortNotBound

    try:
        card = _vcs_cards.get_platform_card(provider)
    except PortNotBound:
        raise
    except Exception as exc:
        try:
            from src.kernel.assembly_selfcheck import attribution_for_exception
            _attr = attribution_for_exception(exc)
        except Exception:
            _attr = {}
        _detail = _attr.get("first_frame") or type(exc).__name__
        _module = _attr.get("module") or ""
        _port = _attr.get("port") or "vcs_cards"
        raise PortNotBound(
            _port,
            hint=(f"provider={provider!r} 平台卡解析失败（端口可能已绑定，但候选模块"
                  f"导入/配置异常）：module={_module or '-'} at={_detail} "
                  f"cause={type(exc).__name__}: {str(exc)[:300]}")) from exc
    if card is None:
        raise PortNotBound(
            "vcs_cards",
            hint=(f"provider={provider!r} 无平台卡（本进程可能未装配 "
                  f"src/api/contracts_wiring.py，或平台卡配置缺失）。"
                  "请在进程入口启动期绑定 kernel 端口并核对 configs/platforms。"))
    return card
