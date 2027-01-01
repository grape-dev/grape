from __future__ import annotations

import json
import os
import re
import time
import threading
from dataclasses import dataclass, field

from src.kernel.config import log
from src.kernel.repo_key import parse_repo_key

from src.domains.runtime.vcs.card_defaults import (
    DEFAULT_BODY_PATHS,
    DEFAULT_CONTENT_KEY_PATHS,
    DEFAULT_OBJECT_FAMILY_PATHS,
    DEFAULT_REDACT_KEYS,
    NON_EVENT_TYPE_VALUES,
)


_VALID_DIALECTS = ("github", "gitlab", "azuredevops")
# basic_pat：HTTP Basic，用户名留空、PAT 当密码（Azure DevOps 的 PAT、Bitbucket app password
# 都是这个形态）。与 private_token/bearer_header 的差别只在请求头怎么拼，不影响接口家族。
_VALID_API_AUTH = {"query_token", "bearer_header", "token_header", "private_token", "basic_pat"}
_VALID_ISSUE_WRITE_FORM = {"repo_path", "owner_param"}
_VALID_BRANCH_CREATE_FORM = {"form", "refs_sha"}
# basic_auth：共享口令放在 Authorization: Basic base64(<用户名>:<口令>) 里（Azure DevOps
# Service Hooks 的"webhook 口令"就是这种形态，用户名不固定，只比对冒号后的口令）。
# 刻意不提供 "none"：那等于对已托管仓库放行任何调用方，与本仓 fail-closed 的取向冲突；
# 平台若真的不带凭据，应当由管理员关掉该仓库的 webhook 而不是留一个后门。
_VALID_WEBHOOK_VERIFY = ("hmac", "token_compare", "basic_auth")
_VALID_WEBHOOK_DIALECTS = ("github_web", "gitee_v5", "gitlab_v4", "azure_devops")
# webhook 创建报文形态。同一 webhook_dialect 下各平台建钩子的 body 并不一样：
# GitHub 是 {name, events, config:{url, secret}}，Gitea 是 {type, events, config:{url, secret}}。
# 把它做成卡能力位，就不用为 Gitea 再开一个 webhook_dialect（那会把创建侧的一堆
# 方言表全撞一遍，而载荷解析其实完全复用 github_web）。
_VALID_WEBHOOK_CREATE_FORM = ("github", "gitea", "azure_devops_service_hooks")
_VALID_CLONE_AUTH = ("x_access_token", "oauth2", "basic_password")

_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
_SIG_HEADER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_SIG_PREFIX_RE = re.compile(r"^[a-z0-9=]{0,16}$")
# clone URL 模板里的占位符：只允许下列名字，其余一律整卡拒绝。
# api_path = api_base 的路径段（Azure DevOps 把 org 放在这里，git URL 也要复用它）。
_CLONE_TPL_PLACEHOLDERS = ("scheme", "host", "owner", "repo", "api_path")
_CLONE_TPL_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


@dataclass(frozen=True)
class PlatformCard:

    provider: str
    name: str
    dialect: str
    host: str
    webhook_path: str
    event_header: str
    api_base: str
    api_auth: str
    webhook_verify: str = "hmac"
    webhook_dialect: str = ""
    # 验签头不再写死 X-Hub-Signature-256（Gitea 发 X-Gitea-Signature、Bitbucket 发 X-Hub-Signature，
    # 且 Gitea 的值是裸 hex 没有 "sha256=" 前缀）。空=沿用 GitHub 约定。
    webhook_sig_header: str = ""
    webhook_sig_prefix: str = ""
    # 建钩子的报文形态（github=name+config，gitea=type+config）。见 _VALID_WEBHOOK_CREATE_FORM。
    webhook_create_form: str = "github"
    # repo_key 的 owner 段是否允许含斜杠（按最后一段切分）。GitLab 子组、Azure DevOps 的
    # org/project 都是多级路径；其余平台 owner 恒为单段。
    owner_is_namespace: bool = False
    # clone URL 形状。空=默认 "{scheme}://{host}/{owner}/{repo}.git"，只有 Azure DevOps
    # （{scheme}://{host}/{owner}/_git/{repo}）这类形状不同的平台才声明。
    clone_url_template: str = ""
    webhook_path_b: bool = False
    webhook_secret_mode: str = "token_compare"
    webhook_owner_required: bool = False
    # Issue #5993 能力位（唯一定义源，provider 中立门禁）：gitee_v5 家族
    # （gitcode/gitee）的 v5 hooks 查询 401/404 上报可操作 502 详情，且支持
    # 随机密钥轮换重建（hooks 列表回显 password 才有对账/轮换面）。调用方
    # 只读能力位，不写 provider/dialect 二元分支。
    webhook_query_40x_detail: bool = False
    webhook_secret_rotation: bool = False
    # Issue #5993 能力位续：hooks 列表回显 password（gitee_v5 家族，复用比对/
    # 轮换对账面）与 ping 自愈复用校验（github_web 家族，GitHub 不回显 secret）。
    webhook_password_echo: bool = False
    webhook_ping_selfheal: bool = False
    # 协作者邀请权限能力位：平台差异由平台卡声明（provider 中立，调用方不写
    # provider/dialect 分支）。invite_permission 为默认邀请 permission；
    # invite_permission_by_owner_type 非空时按仓库所有者类型（User/Organization）
    # 选择 permission，并要求调用方先解析 owner_type（缺失按可重试失败处理）。
    invite_permission: str = "maintain"
    invite_permission_by_owner_type: dict = field(default_factory=dict)
    # 维护者门槛能力位：平台/归属类型决定哪些权限值可视为「维护者」。
    # maintainer_roles 是默认角色集合；maintainer_roles_by_owner_type 非空时按
    # owner_type（User/Organization）覆盖，调用方不写平台或归属类型分支。
    maintainer_roles: tuple = ("admin", "maintain", "maintainer")
    maintainer_roles_by_owner_type: dict = field(default_factory=dict)
    # D105-19：平台默认 workflows 写权限（三态回退位，替代 provider=="github" 硬分派）。
    # github=False（App token 无 workflow scope，push 前删 .github/workflows）；其余平台 True。
    workflows_write: bool = True
    create_repo_options: bool = False
    clone_auth: str = "x_access_token"
    token_env: str = ""
    bot_username: str = ""
    user_images_base: str = ""
    download_base: str = ""
    scheme: str = ""
    pr_web_path: str = ""
    ca_bundle: str = ""
    issue_search: bool = False
    issue_write_form: str = "repo_path"
    branch_create_form: str = "form"
    pr_head_filter: str = "owner_ref"
    owner_identity_token_fallback: bool = False
    milestone_verify_readback: "bool | None" = None
    milestone_id_resolve_to_number: "bool | None" = None
    milestone_due_on_required: "bool | None" = None
    milestone_due_date_only: "bool | None" = None
    milestone_due_time_only: "bool | None" = None
    closing_refs_auto_close_default: "bool | None" = None
    labels_array_form: "bool | None" = None
    labels_color_prefix_hash: "bool | None" = None
    issue_update_owner_path: "bool | None" = None
    issue_body_repo_bare: "bool | None" = None
    pr_comment_id_hex: "bool | None" = None
    legacy_repo_token_getter: "bool | None" = None
    pr_comment_endpoint: str = "pulls"
    pr_labels_via_issues: bool = False
    git_tree_family: str = "v5"
    token_storage_field: str = ""
    webhook_token_field: str = ""
    session_token_field: str = ""
    global_bot_meta_key: str = ""
    global_bot_status_meta_key: str = ""
    pat_create_url: str = ""
    brand_color: str = ""
    legacy_token_symbol: str = ""
    resources: dict = field(default_factory=dict)
    capabilities: tuple = ()
    event_map_overrides: dict = field(default_factory=dict)
    fields_overrides: dict = field(default_factory=dict)
    webhook_action_map: dict = field(default_factory=dict)
    webhook_body_paths: tuple = ()
    webhook_content_key_paths: tuple = ()
    webhook_redact_keys: tuple = ()
    webhook_object_family_paths: tuple = ()

    def token_env_name(self) -> str:
        return self.token_env or f"BOT_{self.provider.upper()}_TOKEN"

    def user_token_env_name(self) -> str:
        return f"USER_{self.provider.upper()}_TOKEN"



class PlatformCardError(ValueError):
    pass


class PlatformCardMissingError(ValueError):

    code = "platform_not_registered"

    def __init__(self, provider: str, detail: str = "", code: str | None = None):
        if code:
            self.code = code
        self.provider = provider
        base = (f"{provider!r} 未注册为仓库平台（no platform card）："
                f"表/契约、configs/platforms 文件、代码内置默认三处都没有该平台")
        super().__init__(f"{base}{('；' + detail) if detail else ''}")


def _build_brand_color(provider: str, raw: dict) -> str:
    c = str(raw.get("brand_color") or "").strip()
    if not c:
        return ""
    if len(c) != 7 or c[0] != "#" or any(ch not in "0123456789abcdefABCDEF" for ch in c[1:]):
        raise PlatformCardError(f"{provider}: brand_color 必须是 #RRGGBB 十六进制色值: {c!r}")
    return c


def _validate_provider_name(provider: str) -> None:
    if "@" in (provider or ""):
        raise PlatformCardError(
            f"provider 名不得包含 '@'（每实例一卡）：{provider!r}——"
            "请为每个自建 GitLab 实例单独建卡，如 gitlab-corp")
    if not provider or not _PROVIDER_NAME_RE.match(provider):
        raise PlatformCardError(
            f"provider 名非法: {provider!r}（仅允许 [A-Za-z0-9_-]，长度 1..64）")


def _validate_host(provider: str, host: str) -> None:
    if not host or not _HOST_RE.match(host) or ".." in host:
        raise PlatformCardError(f"{provider}: host 非法: {host!r}（应为裸主机名，可带端口）")


def _is_private_host(host: str) -> bool:
    import ipaddress as _ip
    raw = str(host or "").strip().rstrip(".")
    if not raw:
        return False
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:raw.index("]")]
    elif raw.count(":") == 1:
        raw = raw.split(":", 1)[0]
    try:
        ip = _ip.ip_address(raw)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        pass
    low = raw.lower()
    if low == "localhost":
        return True
    if "." not in low:
        if re.fullmatch(r"(?:0x)?[0-9a-f]+", low):
            return False
        return True
    return low.endswith((".local", ".internal", ".corp", ".lan", ".home", ".intranet"))


def _scheme_of(url: str) -> str:
    import urllib.parse as _up
    try:
        return (_up.urlsplit(url or "").scheme or "").lower()
    except Exception:
        return ""


def _default_pr_web_path(provider: str, dialect: str) -> str:
    if str(dialect or "").lower() == "gitlab":
        return "-/merge_requests"
    try:
        from src.domains.runtime.vcs.providers import _MODULES
        module = _MODULES.get(str(provider or ""))
        path = str(getattr(module, "PR_WEB_PATH", "") or "").strip().strip("/")
    except (ImportError, AttributeError, TypeError):
        path = ""
    return path or "pull"


def _hostname_only(value: str) -> str:
    import urllib.parse as _up

    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = _up.urlsplit(raw if "://" in raw else f"//{raw}")
        return (parsed.hostname or "").lower()
    except (ValueError, TypeError):
        return ""


def _host_port_parts(value: str) -> tuple[str, "int | None", "int | None"]:
    import urllib.parse as _up

    raw = str(value or "").strip()
    if not raw:
        return "", None, None
    try:
        if "://" in raw:
            parsed = _up.urlsplit(raw)
            scheme = (parsed.scheme or "").lower()
        else:
            parsed = _up.urlsplit(f"//{raw}")
            scheme = ""
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
        default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
        return host, port, default_port
    except Exception:
        return "", None, None


def _endpoint_host_mismatch(host: str, endpoint_url: str) -> bool:
    card_host, card_port, _ = _host_port_parts(host)
    ep_host, ep_port, ep_default = _host_port_parts(endpoint_url)
    if not card_host or not ep_host:
        return False
    if card_host != ep_host:
        return True
    effective_ep = ep_port if ep_port is not None else ep_default
    if card_port is None:
        return ep_port is not None and ep_default is not None and ep_port != ep_default
    return effective_ep != card_port





def scheme_from_endpoints(api_base: str, download_base: str = "") -> str:
    s = _scheme_of(api_base) or _scheme_of(download_base)
    return s if s in ("http", "https") else "https"


def _validate_instance_url(provider: str, name: str, url: str, *, required: bool) -> None:
    if not url:
        if required:
            raise PlatformCardError(f"{provider}: {name} 不能为空")
        return
    import urllib.parse as _up
    try:
        parts = _up.urlsplit(url)
    except Exception:
        raise PlatformCardError(f"{provider}: {name} 非法: {url!r}")
    if parts.scheme not in ("http", "https"):
        raise PlatformCardError(f"{provider}: {name} 必须使用 http/https: {url!r}")
    if not parts.hostname:
        raise PlatformCardError(f"{provider}: {name} 缺少主机名: {url!r}")
    if parts.scheme == "http" and not _is_private_host(parts.hostname):
        raise PlatformCardError(
            f"{provider}: {name} 使用 http 时主机必须为私网/本机地址: {url!r}")
    if parts.username or parts.password or "@" in parts.netloc:
        raise PlatformCardError(f"{provider}: {name} 不得内嵌凭据: {url!r}")
    if parts.query or parts.fragment:
        raise PlatformCardError(f"{provider}: {name} 不得包含 query/fragment: {url!r}")
    path = parts.path or ""
    if ".." in path.split("/"):
        raise PlatformCardError(f"{provider}: {name} 不得包含 '..' 路径段: {url!r}")


def _build_ca_bundle(provider: str, raw: dict) -> str:
    raw_ca = str(raw.get("ca_bundle") or "").strip()
    if not raw_ca:
        return ""
    import os as _os
    if "\x00" in raw_ca or not _os.path.isabs(raw_ca):
        raise PlatformCardError(f"{provider}: ca_bundle 必须是绝对路径: {raw_ca!r}")
    if not _os.path.isfile(raw_ca):
        raise PlatformCardError(f"{provider}: ca_bundle 文件不存在: {raw_ca!r}")
    return raw_ca


_VALID_QUERY_STATES = {"open", "closed", "all"}


_VALID_CAPABILITIES = {
    "issues.query", "issues.create", "issues.update",
    "pulls.create", "pulls.comment",
    "branch.create", "webhook.verify", "repo.host",
}


def _build_capabilities(provider: str, raw: dict, rules: dict) -> tuple:
    caps = raw.get("capabilities")
    if caps in (None, []):
        return ()
    if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
        raise PlatformCardError(f"{provider}: capabilities 必须是字符串数组: {caps!r}")
    unknown = set(caps) - _VALID_CAPABILITIES
    if unknown:
        raise PlatformCardError(
            f"{provider}: capabilities 含未登记能力 {sorted(unknown)}，"
            f"允许枚举: {sorted(_VALID_CAPABILITIES)}（新增须同步消费侧检查点）")
    from src.domains.runtime.vcs.providers import _MODULES
    for cap in caps:
        if "." not in cap:
            continue
        if cap in rules.get("rules", {}) or f"{cap}" in rules.get("rules", {}):
            continue
        if provider in _MODULES:
            continue
        raise PlatformCardError(
            f"{provider}: capabilities 声明了 {cap!r} 但无承载"
            f"（resources.rules 缺 {cap!r} 键且无代码模块）——声明了做不到的能力")
    return tuple(sorted(set(caps)))


def card_capabilities(provider: str, card: "PlatformCard | None" = None) -> "tuple | None":
    card = card or get_platform_card(provider)
    if card is None:
        return None
    return tuple(card.capabilities) if card.capabilities else None


def require_capability(provider: str, capability: str,
                       card: "PlatformCard | None" = None) -> None:
    caps = card_capabilities(provider, card=card)
    if caps is not None and capability not in caps:
        raise PlatformCardError(
            f"{provider}: 未声明能力 {capability!r}（声明集 {list(caps)}）——"
            "该平台不支持此操作，显式拒绝而非静默降级")


_COMMON_TRIGGER_FIELDS = {"number"}


def _build_resources(provider: str, raw: dict) -> dict:
    res = raw.get("resources")
    if res in (None, {}):
        return {}
    if not isinstance(res, dict):
        raise PlatformCardError(f"{provider}: resources 必须是对象: {res!r}")
    unknown = set(res.keys()) - {"repo_segment", "path_map", "query_state", "rules"}
    if unknown:
        raise PlatformCardError(f"{provider}: resources 含未知键 {sorted(unknown)}")
    out: dict = {}

    seg = str(res.get("repo_segment") or "repos/{owner}/{repo}")
    if "{owner}" not in seg or "{repo}" not in seg:
        raise PlatformCardError(f"{provider}: resources.repo_segment 必须含 {{owner}}/{{repo}} 占位符: {seg!r}")
    if seg.startswith("/"):
        raise PlatformCardError(f"{provider}: resources.repo_segment 不应以 / 开头: {seg!r}")
    out["repo_segment"] = seg

    path_map = res.get("path_map") or {}
    if not isinstance(path_map, dict):
        raise PlatformCardError(f"{provider}: resources.path_map 必须是对象: {path_map!r}")
    for k, v in path_map.items():
        if not (isinstance(k, str) and k.startswith("/")) or not (isinstance(v, str) and v.startswith("/")):
            raise PlatformCardError(f"{provider}: resources.path_map 键值必须是 / 开头的路径: {k!r}: {v!r}")
    out["path_map"] = dict(path_map)

    qs = res.get("query_state") or {}
    if not isinstance(qs, dict):
        raise PlatformCardError(f"{provider}: resources.query_state 必须是对象: {qs!r}")
    bad = set(qs.keys()) - _VALID_QUERY_STATES
    if bad:
        raise PlatformCardError(f"{provider}: resources.query_state 键必须是 {'/'.join(sorted(_VALID_QUERY_STATES))}: {sorted(bad)}")
    out["query_state"] = {str(k): str(v) for k, v in qs.items()}

    rules = res.get("rules") or {}
    if not isinstance(rules, dict):
        raise PlatformCardError(f"{provider}: resources.rules 必须是对象: {rules!r}")
    for key, rule in rules.items():
        if not isinstance(key, str) or "." not in key or not all(key.split(".")):
            raise PlatformCardError(f"{provider}: resources.rules 键必须形如 '<resource>.<op>': {key!r}")
        if not isinstance(rule, dict):
            raise PlatformCardError(f"{provider}: resources.rules[{key!r}] 必须是对象: {rule!r}")
        for field_name, r in rule.items():
            if isinstance(r, str) and r:
                continue
            if not isinstance(r, dict):
                raise PlatformCardError(
                    f"{provider}: resources.rules[{key!r}][{field_name!r}] 必须是 str/"
                    '{"drop": true}/{"native": ..., "values": ...}: {r!r}')
            if r.get("drop"):
                continue
            if "template" in r:
                if r.get("values") is not None or "transform" in r or "drop" in r:
                    raise PlatformCardError(
                        f"{provider}: resources.rules[{key!r}][{field_name!r}] "
                        "template 与 values/drop/transform 互斥: {r!r}")
                mode = r.get("mode") or "replace"
                if mode not in ("replace", "append", "prepend"):
                    raise PlatformCardError(
                        f"{provider}: resources.rules[{key!r}][{field_name!r}] "
                        f"mode 必须是 replace/append/prepend: {mode!r}")
                tmpl = r.get("template")
                if not isinstance(tmpl, str) or not tmpl:
                    raise PlatformCardError(
                        f"{provider}: resources.rules[{key!r}][{field_name!r}] "
                        f"template 必须是非空字符串: {tmpl!r}")
                placeholders = set(re.findall(r"\{(\w+)\}", tmpl))
                if not placeholders:
                    raise PlatformCardError(
                        f"{provider}: resources.rules[{key!r}][{field_name!r}] "
                        "template 至少含 1 个 {占位符}（防误用为纯字面量）")
                res_key, res_op = key.split(".", 1)
                from src.domains.runtime.vcs.providers.github import default_rule_fields
                allowed = (default_rule_fields(res_key, res_op) | set(rule.keys())
                              | _COMMON_TRIGGER_FIELDS)
                unknown_ph = placeholders - allowed
                if unknown_ph:
                    raise PlatformCardError(
                        f"{provider}: resources.rules[{key!r}][{field_name!r}] "
                        f"占位符 {sorted(unknown_ph)} 不在该 (resource,op) 中性字段集 "
                        f"{sorted(allowed)}（拼写错构建期即红）")
                bad_trigger = r.get("trigger")
                if bad_trigger is not None and bad_trigger not in allowed:
                    raise PlatformCardError(
                        f"{provider}: resources.rules[{key!r}][{field_name!r}] "
                        f"trigger {bad_trigger!r} 不在中性字段集 {sorted(allowed)}")
                continue
            if "native" not in r:
                raise PlatformCardError(
                    f"{provider}: resources.rules[{key!r}][{field_name!r}] 缺 native"
                    f"（合法形态 str / drop:true / native+values）: {r!r}")
            values = r.get("values")
            if values is not None and not isinstance(values, dict):
                raise PlatformCardError(f"{provider}: resources.rules[{key!r}][{field_name!r}].values 必须是对象: {values!r}")
    out["rules"] = dict(rules)
    return out


_CANONICAL_EVENT_NAMES: frozenset | None = None


def _canonical_event_names() -> frozenset:
    global _CANONICAL_EVENT_NAMES
    if _CANONICAL_EVENT_NAMES is None:
        from .event_types import (
            ALL_ISSUE_EVENTS, ALL_PR_EVENTS,
            PUSH, TAG_CREATED, RELEASE_CREATED, BUILD_START, BUILD_FAILURE,
            DEPLOY_START, DEPLOY_FINISH,
        )
        _CANONICAL_EVENT_NAMES = frozenset(
            set(ALL_ISSUE_EVENTS) | set(ALL_PR_EVENTS) | {
                PUSH, TAG_CREATED, RELEASE_CREATED, BUILD_START, BUILD_FAILURE,
                DEPLOY_START, DEPLOY_FINISH,
            } | NON_EVENT_TYPE_VALUES)
    return _CANONICAL_EVENT_NAMES


def _validate_webhook_map_value(provider: str, key: str, value) -> None:
    allowed = _canonical_event_names()
    if not isinstance(value, str) or not value:
        raise PlatformCardError(f"{provider}: webhook_action_map[{key!r}] 必须是 canonical 事件类型字符串: {value!r}")
    if value not in allowed:
        raise PlatformCardError(
            f"{provider}: webhook_action_map[{key!r}]={value!r} 不是登记的事件类型 "
            f"（合法值见 src/domains/runtime/vcs/event_types.py）")


def _build_webhook_action_map(provider: str, raw: dict) -> dict:
    value = raw.get("webhook_action_map")
    if value in (None, {}):
        return {}
    if not isinstance(value, dict):
        raise PlatformCardError(f"{provider}: webhook_action_map 必须是对象: {value!r}")
    out: dict = {}
    for key, sub in value.items():
        if not isinstance(key, str) or not key:
            raise PlatformCardError(f"{provider}: webhook_action_map 键必须是字符串: {key!r}")
        if isinstance(sub, dict):
            _sub = {}
            for verb, event_type in sub.items():
                if not isinstance(verb, str) or not verb:
                    raise PlatformCardError(
                        f"{provider}: webhook_action_map[{key!r}] 动作键必须是字符串: {verb!r}")
                _validate_webhook_map_value(provider, f"{key}.{verb}", event_type)
                _sub[verb.lower()] = event_type
            out[key] = _sub
        else:
            _validate_webhook_map_value(provider, key, sub)
            out[key] = sub
    return out


_DEFAULT_BODY_PATHS = DEFAULT_BODY_PATHS
_DEFAULT_CONTENT_KEY_PATHS = DEFAULT_CONTENT_KEY_PATHS
_DEFAULT_OBJECT_FAMILY_PATHS = DEFAULT_OBJECT_FAMILY_PATHS


def _build_webhook_paths(provider: str, raw: dict, key: str, default: tuple) -> tuple:
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, (list, tuple)):
        raise PlatformCardError(f"{provider}: {key} 必须是字符串数组: {value!r}")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PlatformCardError(f"{provider}: {key} 路径必须是非空字符串: {item!r}")
        path = item.strip()
        if any(not seg for seg in path.split(".")):
            raise PlatformCardError(f"{provider}: {key} 路径含空段: {path!r}")
        out.append(path)
    return tuple(out)


def _build_webhook_object_family_paths(provider: str, raw: dict) -> tuple:
    value = raw.get("webhook_object_family_paths")
    if value is None:
        return _DEFAULT_OBJECT_FAMILY_PATHS
    if not isinstance(value, (list, tuple)):
        raise PlatformCardError(
            f"{provider}: webhook_object_family_paths 必须是数组: {value!r}")
    out = []
    for item in value:
        if isinstance(item, str):
            path = item.strip()
            if not path or any(not seg for seg in path.split(".")):
                raise PlatformCardError(
                    f"{provider}: webhook_object_family_paths 路径非法: {item!r}")
            out.append(path)
        elif isinstance(item, dict):
            path = str(item.get("path") or "").strip()
            if not path or any(not seg for seg in path.split(".")):
                raise PlatformCardError(
                    f"{provider}: webhook_object_family_paths.path 非法: {item!r}")
            if "equals" not in item:
                raise PlatformCardError(
                    f"{provider}: webhook_object_family_paths 对象必须含 equals（可为 null）: {item!r}")
            out.append({"path": path, "equals": item.get("equals")})
        else:
            raise PlatformCardError(
                f"{provider}: webhook_object_family_paths 项必须是字符串或对象: {item!r}")
    return tuple(out)


def _build_webhook_redact_keys(provider: str, raw: dict) -> tuple:
    value = raw.get("webhook_redact_keys")
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise PlatformCardError(f"{provider}: webhook_redact_keys 必须是字符串数组: {value!r}")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PlatformCardError(f"{provider}: webhook_redact_keys 键必须是非空字符串: {item!r}")
        out.append(item.strip())
    return tuple(out)


def _explicit_or_default(raw: dict, key: str, default: str) -> str:
    if key in raw:
        return str(raw.get(key) or "")
    return default


def _opt_bool(raw: dict, key: str) -> "bool | None":
    if key in raw:
        v = raw.get(key)
        if isinstance(v, bool):
            return v
        if v is None or str(v).strip() == "":
            return None
        return str(v).strip().lower() in ("1", "true", "yes", "on")
    return None


from src.domains.runtime.vcs.card_overrides import (
    CardOverrides as _CardOverrides,
    diff_card_fields as _diff_card_fields,
)


def card_field_overrides(submitted: dict, card: "PlatformCard") -> dict:
    return _diff_card_fields(submitted, card)


def apply_card_overrides(base_raws: dict, overrides: dict) -> None:
    _CardOverrides.from_mapping(overrides).apply_to(base_raws)


def _card_role_list(provider: str, field: str, raw_value, *,
                    default: tuple = ()) -> tuple:
    if raw_value is None:
        return tuple(default)
    if not isinstance(raw_value, (list, tuple, set)):
        raise PlatformCardError(f"{provider}: {field} 必须是字符串数组")
    out: list[str] = []
    for item in raw_value:
        role = str(item or "").strip().lower()
        if role and role not in out:
            out.append(role)
    return tuple(out)


def normalize_owner_type(raw_key) -> str:
    """仓库所有者类型归一化唯一实现：User / Organization；未知返回空串。"""
    _low = str(raw_key or "").strip().lower()
    if _low == "user":
        return "User"
    if _low in ("organization", "org"):
        return "Organization"
    return ""


def _card_owner_type_key(provider: str, field: str, raw_key) -> str:
    _raw = str(raw_key or "").strip()
    _normalized = normalize_owner_type(raw_key)
    if _raw and not _normalized:
        raise PlatformCardError(
            f"{provider}: {field} 归属类型必须是 User/Organization: {raw_key!r}")
    return _normalized


def build_platform_card(provider: str, raw: dict) -> PlatformCard:
    if not isinstance(provider, str):
        raise PlatformCardError(f"provider 名非法: {provider!r}")
    _validate_provider_name(provider)
    if not isinstance(raw, dict):
        raise PlatformCardError(f"{provider}: 配置必须是对象")
    _builtin_raw = _DEFAULT_CARDS_RAW.get(provider) or {}
    for _field in ("webhook_path_b", "webhook_secret_mode",
                   "invite_permission", "invite_permission_by_owner_type",
                   "maintainer_roles", "maintainer_roles_by_owner_type"):
        if _field not in raw and _field in _builtin_raw:
            raw = {**raw, _field: _builtin_raw[_field]}
    dialect = raw.get("dialect", "github")
    if dialect not in _VALID_DIALECTS:
        raise PlatformCardError(f"{provider}: dialect 必须是 {'/'.join(_VALID_DIALECTS)}，得到 {dialect!r}")
    host = str(raw.get("host") or "").strip()
    _validate_host(provider, host)
    raw_scheme = str(raw.get("scheme") or "").strip().lower()
    if raw_scheme and raw_scheme not in ("http", "https"):
        raise PlatformCardError(f"{provider}: scheme 必须是 http/https，得到 {raw.get('scheme')!r}")
    if raw_scheme == "http" and not _is_private_host(host):
        raise PlatformCardError(
            f"{provider}: scheme 为 http 时 host 必须为私网/本机地址: {host!r}")
    explicit_api_base = str(raw.get("api_base") or "").strip()
    explicit_download_base = str(raw.get("download_base") or "").strip()
    url_scheme = (raw_scheme
                  or scheme_from_endpoints(explicit_api_base, explicit_download_base))
    webhook_path = str(raw.get("webhook_path") or f"/webhook/{provider}")
    if not webhook_path.startswith("/webhook/") or len(webhook_path) <= len("/webhook/"):
        raise PlatformCardError(f"{provider}: webhook_path 必须形如 /webhook/<name>: {webhook_path!r}")
    api_base = str(raw.get("api_base")
                   or _scheme_default(_dialect_default(dialect, "api_base", host), url_scheme)
                   or f"{url_scheme}://{host}").strip().rstrip("/")
    _validate_instance_url(provider, "api_base", api_base, required=True)
    download_base = str(raw.get("download_base")
                        or _scheme_default(_dialect_default(dialect, "download_base", host),
                                           url_scheme)
                        or "").strip().rstrip("/")
    _validate_instance_url(provider, "download_base", download_base, required=False)
    if "http" in (_scheme_of(api_base), _scheme_of(download_base)) \
            and not _is_private_host(host):
        raise PlatformCardError(
            f"{provider}: 存在 http 端点时 host 必须为私网/本机地址: {host!r}")
    if provider not in _DEFAULT_CARDS_RAW:
        for field_name, field_url in (("api_base", api_base),
                                      ("download_base", download_base)):
            if not field_url or not _endpoint_host_mismatch(host, field_url):
                continue
            endpoint_host, _, _ = _host_port_parts(field_url)
            if _scheme_of(field_url) == "http":
                raise PlatformCardError(
                    f"{provider}: {field_name} 与 card host 不一致"
                    f"（http 端点必须同主机同端口）: host={host!r} "
                    f"endpoint_host={endpoint_host!r}")
            log.warning(
                "platform card %s: %s host %r differs from card host %r",
                provider, field_name, endpoint_host, _hostname_only(host))
    url_scheme = scheme_from_endpoints(api_base, download_base)
    api_auth = (raw.get("api_auth") or _dialect_default(dialect, "api_auth", host)
                or ("query_token" if dialect == "github" else "bearer_header"))
    if api_auth not in _VALID_API_AUTH:
        raise PlatformCardError(f"{provider}: api_auth 必须是 {'/'.join(_VALID_API_AUTH)}")
    webhook_verify = raw.get("webhook_verify", "hmac" if dialect == "github" else "token_compare")
    if webhook_verify not in _VALID_WEBHOOK_VERIFY:
        raise PlatformCardError(f"{provider}: webhook_verify 必须是 {'/'.join(_VALID_WEBHOOK_VERIFY)}")
    webhook_dialect = str(raw.get("webhook_dialect")
                          or _dialect_default(dialect, "webhook_dialect", host) or "")
    if webhook_dialect and webhook_dialect not in _VALID_WEBHOOK_DIALECTS:
        raise PlatformCardError(f"{provider}: webhook_dialect 必须是 {'/'.join(_VALID_WEBHOOK_DIALECTS)}: {webhook_dialect!r}")
    _legacy_path_b = bool(raw.get("webhook_path_b", False)) or (webhook_dialect == "gitlab_v4")
    _raw_secret_mode = str(raw.get("webhook_secret_mode") or "").strip()
    if _raw_secret_mode == "token_compare":
        _webhook_secret_mode = "token_compare"
    elif _raw_secret_mode == "random_secret":
        _webhook_secret_mode = "random_secret"
    else:
        _webhook_secret_mode = "random_secret" if _legacy_path_b else "token_compare"
    webhook_path_b = (_webhook_secret_mode == "random_secret")
    webhook_owner_required = (webhook_dialect == "github_web")
    # Issue #5993 能力位：gitee_v5 家族（gitcode/gitee）派生两项 webhook 能力——
    # 查询 401/404 可操作 502 详情 + 支持随机密钥轮换重建（v5 hooks 回显
    # password）。卡 raw 可显式覆盖（新平台复用 v5 家族时自动获得，非 v5 平台
    # 默认关闭）。调用点只读能力位（provider 中立门禁 #5993）。
    webhook_sig_header = str(raw.get("webhook_sig_header") or "").strip()
    webhook_sig_prefix = raw.get("webhook_sig_prefix")
    webhook_sig_prefix = "" if webhook_sig_prefix is None else str(webhook_sig_prefix)
    if webhook_sig_header or webhook_sig_prefix:
        if webhook_verify != "hmac":
            raise PlatformCardError(
                f"{provider}: webhook_sig_header/webhook_sig_prefix 只对 webhook_verify='hmac' 有意义，"
                f"当前 webhook_verify={webhook_verify!r}")
        if webhook_sig_header and not _SIG_HEADER_RE.match(webhook_sig_header):
            raise PlatformCardError(
                f"{provider}: webhook_sig_header 非法: {webhook_sig_header!r}（应为 HTTP 头名）")
        if webhook_sig_prefix and not _SIG_PREFIX_RE.match(webhook_sig_prefix):
            raise PlatformCardError(
                f"{provider}: webhook_sig_prefix 非法: {webhook_sig_prefix!r}"
                f"（允许空串或形如 sha256= 的短前缀）")
    webhook_create_form = str(raw.get("webhook_create_form") or "github").strip()
    if webhook_create_form not in _VALID_WEBHOOK_CREATE_FORM:
        raise PlatformCardError(
            f"{provider}: webhook_create_form 必须是 "
            f"{'/'.join(_VALID_WEBHOOK_CREATE_FORM)}: {webhook_create_form!r}")
    # owner 段是否多级：GitLab 子组默认多级（历史行为，保持兼容），其余平台按声明。
    owner_is_namespace = bool(raw.get("owner_is_namespace", dialect == "gitlab"))
    clone_url_template = str(raw.get("clone_url_template") or "").strip()
    if clone_url_template:
        _bad = [p for p in _CLONE_TPL_PLACEHOLDER_RE.findall(clone_url_template)
                if p not in _CLONE_TPL_PLACEHOLDERS]
        if _bad:
            raise PlatformCardError(
                f"{provider}: clone_url_template 含未知占位符 {sorted(set(_bad))}"
                f"（只允许 {'/'.join(_CLONE_TPL_PLACEHOLDERS)}）")
        if "{repo}" not in clone_url_template:
            raise PlatformCardError(
                f"{provider}: clone_url_template 必须含 {{repo}}: {clone_url_template!r}")
        if "://" not in clone_url_template:
            raise PlatformCardError(
                f"{provider}: clone_url_template 必须是完整 URL（含 ://）: {clone_url_template!r}")
    webhook_path_b = bool(raw.get("webhook_path_b", False)) or (webhook_dialect == "gitlab_v4") \
        or (provider == "gitcode")
    webhook_query_40x_detail = bool(raw.get("webhook_query_40x_detail", False)) \
        or (webhook_dialect == "gitee_v5")
    webhook_secret_rotation = bool(raw.get("webhook_secret_rotation", False)) \
        or (webhook_dialect == "gitee_v5")
    webhook_password_echo = bool(raw.get("webhook_password_echo", False)) \
        or (webhook_dialect == "gitee_v5")
    webhook_ping_selfheal = bool(raw.get("webhook_ping_selfheal", False)) \
        or (webhook_dialect == "github_web")
    # 协作者邀请权限能力位：默认值按平台卡声明；按 owner_type 的映射键统一规范为
    # User / Organization，避免平台卡写大小写变体造成静默取不到值。
    invite_permission = str(raw.get("invite_permission") or "maintain").strip() or "maintain"
    _raw_invite_by_type = raw.get("invite_permission_by_owner_type") or {}
    if not isinstance(_raw_invite_by_type, dict):
        raise PlatformCardError(f"{provider}: invite_permission_by_owner_type 必须是对象")
    _invite_by_type: dict = {}
    for _ot_key, _ot_perm in _raw_invite_by_type.items():
        _ot_norm = _card_owner_type_key(
            provider, "invite_permission_by_owner_type", _ot_key)
        _ot_val = str(_ot_perm or "").strip()
        if _ot_norm and _ot_val:
            _invite_by_type[_ot_norm] = _ot_val
    maintainer_roles = _card_role_list(
        provider, "maintainer_roles", raw.get("maintainer_roles"),
        default=("admin", "maintain", "maintainer"))
    _raw_maintainer_by_type = raw.get("maintainer_roles_by_owner_type") or {}
    if not isinstance(_raw_maintainer_by_type, dict):
        raise PlatformCardError(
            f"{provider}: maintainer_roles_by_owner_type 必须是对象")
    _maintainer_by_type: dict = {}
    for _ot_key, _ot_roles in _raw_maintainer_by_type.items():
        _ot_norm = _card_owner_type_key(
            provider, "maintainer_roles_by_owner_type", _ot_key)
        if not _ot_norm:
            continue
        _maintainer_by_type[_ot_norm] = _card_role_list(
            provider, f"maintainer_roles_by_owner_type[{_ot_norm}]", _ot_roles)
    clone_auth = (raw.get("clone_auth") or _dialect_default(dialect, "clone_auth", host)
                  or "x_access_token")
    if clone_auth not in _VALID_CLONE_AUTH:
        raise PlatformCardError(f"{provider}: clone_auth 必须是 {'/'.join(_VALID_CLONE_AUTH)}")
    token_env = str(raw.get("token_env") or "").strip()
    if token_env and (not token_env.isupper() or not token_env.replace("_", "").isalnum()):
        raise PlatformCardError(f"{provider}: token_env 必须是大写下划线命名: {token_env!r}")
    issue_write_form = str(raw.get("issue_write_form") or "repo_path")
    if issue_write_form not in _VALID_ISSUE_WRITE_FORM:
        raise PlatformCardError(f"{provider}: issue_write_form 必须是 {'/'.join(_VALID_ISSUE_WRITE_FORM)}: {issue_write_form!r}")
    branch_create_form = str(raw.get("branch_create_form", "form"))
    if branch_create_form not in _VALID_BRANCH_CREATE_FORM:
        raise PlatformCardError(f"{provider}: branch_create_form 必须是 {'/'.join(_VALID_BRANCH_CREATE_FORM)}: {branch_create_form!r}")
    pr_head_filter = str(raw.get("pr_head_filter") or "owner_ref")
    if pr_head_filter not in ("owner_ref", "bare_ref"):
        raise PlatformCardError(f"{provider}: pr_head_filter 必须是 owner_ref/bare_ref: {pr_head_filter!r}")
    owner_identity_token_fallback = bool(raw.get("owner_identity_token_fallback", False))
    pr_comment_endpoint = str(raw.get("pr_comment_endpoint") or "pulls")
    if pr_comment_endpoint not in ("pulls", "issues"):
        raise PlatformCardError(f"{provider}: pr_comment_endpoint 必须是 pulls/issues: {pr_comment_endpoint!r}")
    pr_labels_via_issues = bool(raw.get("pr_labels_via_issues") or False)
    git_tree_family = str(raw.get("git_tree_family") or "v5")
    if git_tree_family not in ("github_api", "v5"):
        raise PlatformCardError(f"{provider}: git_tree_family 必须是 github_api/v5: {git_tree_family!r}")
    pr_web_path = str(raw.get("pr_web_path") or "").strip().strip("/")
    if not pr_web_path:
        pr_web_path = _default_pr_web_path(provider, dialect)
    _res_built = _build_resources(provider, raw)
    return PlatformCard(
        provider=provider,
        name=str(raw.get("name") or provider.capitalize()),
        dialect=dialect,
        host=host,
        scheme=url_scheme,
        pr_web_path=pr_web_path,
        webhook_path=webhook_path,
        event_header=str(raw.get("event_header")
                         or _dialect_default(dialect, "event_header", host)
                         or f"X-{provider.capitalize()}-Event"),
        api_base=api_base,
        api_auth=api_auth,
        webhook_verify=webhook_verify,
        webhook_dialect=webhook_dialect,
        webhook_sig_header=webhook_sig_header,
        webhook_sig_prefix=webhook_sig_prefix,
        webhook_create_form=webhook_create_form,
        owner_is_namespace=owner_is_namespace,
        clone_url_template=clone_url_template,
        webhook_path_b=webhook_path_b,
        webhook_secret_mode=_webhook_secret_mode,
        webhook_owner_required=webhook_owner_required,
        webhook_query_40x_detail=webhook_query_40x_detail,
        webhook_secret_rotation=webhook_secret_rotation,
        webhook_password_echo=webhook_password_echo,
        webhook_ping_selfheal=webhook_ping_selfheal,
        invite_permission=invite_permission,
        invite_permission_by_owner_type=_invite_by_type,
        maintainer_roles=maintainer_roles,
        maintainer_roles_by_owner_type=_maintainer_by_type,
        workflows_write=bool(raw.get("workflows_write", True)),
        create_repo_options=bool(raw.get("create_repo_options", False)),
        clone_auth=clone_auth,
        token_env=token_env,
        bot_username=str(raw.get("bot_username") or ""),
        user_images_base=str(raw.get("user_images_base") or ""),
        download_base=download_base,
        ca_bundle=_build_ca_bundle(provider, raw),
        issue_search=bool(raw.get("issue_search", False)),
        issue_write_form=str(raw.get("issue_write_form", "repo_path")),
        branch_create_form=str(raw.get("branch_create_form", "form")),
        pr_head_filter=pr_head_filter,
        owner_identity_token_fallback=owner_identity_token_fallback,
        milestone_verify_readback=_opt_bool(raw, "milestone_verify_readback"),
        milestone_id_resolve_to_number=_opt_bool(raw, "milestone_id_resolve_to_number"),
        milestone_due_on_required=_opt_bool(raw, "milestone_due_on_required"),
        milestone_due_date_only=_opt_bool(raw, "milestone_due_date_only"),
        milestone_due_time_only=_opt_bool(raw, "milestone_due_time_only"),
        closing_refs_auto_close_default=_opt_bool(raw, "closing_refs_auto_close_default"),
        labels_array_form=_opt_bool(raw, "labels_array_form"),
        labels_color_prefix_hash=_opt_bool(raw, "labels_color_prefix_hash"),
        issue_update_owner_path=_opt_bool(raw, "issue_update_owner_path"),
        issue_body_repo_bare=_opt_bool(raw, "issue_body_repo_bare"),
        pr_comment_id_hex=_opt_bool(raw, "pr_comment_id_hex"),
        legacy_repo_token_getter=_opt_bool(raw, "legacy_repo_token_getter"),
        pr_comment_endpoint=str(raw.get("pr_comment_endpoint", "pulls")),
        pr_labels_via_issues=bool(raw.get("pr_labels_via_issues", False)),
        git_tree_family=str(raw.get("git_tree_family", "v5")),
        token_storage_field=_explicit_or_default(raw, "token_storage_field", f"bot_{provider}_token"),
        webhook_token_field=_explicit_or_default(raw, "webhook_token_field", f"{provider}_webhook_token"),
        session_token_field=str(raw.get("session_token_field") or f"repo_{provider}_token"),
        global_bot_meta_key=str(raw.get("global_bot_meta_key") or f"global_bot_{provider}_token"),
        global_bot_status_meta_key=str(raw.get("global_bot_status_meta_key")
                                       or f"global_{provider}_bot_token_status"),
        pat_create_url=str(raw.get("pat_create_url")
                           or _scheme_default(
                               _dialect_default(dialect, "pat_create_url", host), url_scheme)
                           or f"{url_scheme}://{host}/profile/personal_access_tokens"),
        brand_color=_build_brand_color(provider, raw),
        legacy_token_symbol=str(raw.get("legacy_token_symbol") or "").strip(),
        resources=_res_built,
        capabilities=_build_capabilities(provider, raw, _res_built),
        event_map_overrides=dict(raw.get("event_map") or {}),
        fields_overrides=dict(raw.get("fields") or {}),
        webhook_action_map=_build_webhook_action_map(provider, raw),
        webhook_body_paths=_build_webhook_paths(provider, raw, "webhook_body_paths", _DEFAULT_BODY_PATHS),
        webhook_content_key_paths=_build_webhook_paths(provider, raw, "webhook_content_key_paths", _DEFAULT_CONTENT_KEY_PATHS),
        webhook_redact_keys=_build_webhook_redact_keys(provider, raw),
        webhook_object_family_paths=_build_webhook_object_family_paths(provider, raw),
    )


_DIALECT_DEFAULTS: dict[str, dict] = {
    "gitlab": {
        "api_base": "https://{host}/api/v4",
        "api_auth": "private_token",
        "clone_auth": "oauth2",
        "webhook_dialect": "gitlab_v4",
        "event_header": "X-Gitlab-Event",
        "download_base": "https://{host}",
        "pat_create_url": "https://{host}/-/user_settings/personal_access_tokens",
    },
}


def _scheme_default(value: str, scheme: str) -> str:
    if value.startswith("https://") and scheme in ("http", "https"):
        return f"{scheme}://{value[len('https://'):]}"
    return value


def _dialect_default(dialect: str, key: str, host: str) -> str:
    tpl = str((_DIALECT_DEFAULTS.get(dialect) or {}).get(key) or "")
    return tpl.replace("{host}", host) if tpl else ""


def default_pat_create_url(dialect: str, host: str, scheme: str = "https") -> str:
    tpl = _dialect_default(str(dialect or ""), "pat_create_url", str(host or ""))
    if not tpl and host:
        tpl = f"https://{host}/profile/personal_access_tokens"
    return _scheme_default(tpl, scheme if scheme in ("http", "https") else "https")


_DEFAULT_CARDS_RAW: dict[str, dict] = {
    "gitcode": {
        "name": "GitCode", "dialect": "github", "host": "gitcode.com",
        "webhook_dialect": "gitee_v5", "pr_head_filter": "bare_ref",
        "webhook_path": "/webhook/gitcode", "event_header": "X-GitCode-Event",
        "api_base": "https://gitcode.com/api/v5", "api_auth": "query_token",
        "webhook_verify": "hmac", "clone_auth": "x_access_token",
        "create_repo_options": True,
        "bot_username": "my_grape_bot",
        "webhook_path_b": True,
        "webhook_secret_mode": "random_secret",
        "user_images_base": "https://raw.gitcode.com/user-images",
        "download_base": "https://raw.gitcode.com",
        "invite_permission": "admin",
        "maintainer_roles": ("admin", "maintain", "maintainer"),
    },
    "github": {
        "name": "GitHub", "dialect": "github", "host": "github.com",
        "webhook_dialect": "github_web", "workflows_write": False,
        "create_repo_options": True,
        "issue_search": True, "branch_create_form": "refs_sha",
        "webhook_path": "/webhook/github", "event_header": "X-GitHub-Event",
        "api_base": "https://api.github.com", "api_auth": "token_header",
        "webhook_verify": "hmac", "clone_auth": "x_access_token",
        "download_base": "https://codeload.github.com",
        "pat_create_url": "https://github.com/settings/tokens",
        "pr_comment_endpoint": "issues", "pr_labels_via_issues": True,
        "git_tree_family": "github_api",
        "invite_permission": "maintain",
        "invite_permission_by_owner_type": {"User": "push", "Organization": "maintain"},
        "maintainer_roles": ("admin", "maintain"),
        "maintainer_roles_by_owner_type": {
            "User": ("admin", "write", "push"),
            "Organization": ("admin", "maintain"),
        },
    },
    "gitlab": {
        "name": "GitLab", "dialect": "gitlab", "host": "gitlab.com",
        "webhook_dialect": "gitlab_v4",
        "webhook_path": "/webhook/gitlab", "event_header": "X-Gitlab-Event",
        "api_base": "https://gitlab.com/api/v4", "api_auth": "private_token",
        "webhook_verify": "token_compare", "clone_auth": "oauth2",
        "download_base": "https://gitlab.com",
        "token_storage_field": "", "webhook_token_field": "",
        "webhook_secret_mode": "random_secret",
        "invite_permission": "maintainer",
        "maintainer_roles": ("admin", "maintain", "maintainer"),
    },
}

_DEFAULT_WEBHOOK_DECLARATIONS: dict[str, dict] = {
    "gitcode": {
        "webhook_action_map": {
            "issue": {"open": "issue_opened", "create": "issue_opened",
                      "close": "issue_closed", "reopen": "issue_reopened",
                      "update": "issue_updated"},
            "merge_request": {"merge": "pull_request_merged",
                              "open": "pull_request_opened",
                              "update": "pull_request_updated",
                              "close": "pull_request_closed",
                              "reopen": "pull_request_opened",
                              "review": "pull_request_review",
                              "approve": "pull_request_review"},
        },
    },
    "github": {
        "webhook_action_map": {
            "issue": {"opened": "issue_opened", "closed": "issue_closed",
                      "reopened": "issue_reopened", "edited": "issue_updated",
                      "assigned": "issue_assigned", "unassigned": "issue_assigned",
                      "labeled": "issue_labeled", "unlabeled": "issue_labeled"},
            "pull_request": {"opened": "pull_request_opened",
                             "reopened": "pull_request_opened",
                             "edited": "pull_request_updated",
                             "synchronize": "pull_request_updated",
                             "merge": "pull_request_merged"},
        },
    },
    "gitlab": {
        "webhook_action_map": {
            "issue": {"open": "issue_opened", "close": "issue_closed",
                      "reopen": "issue_reopened", "update": "issue_updated"},
            "pull_request": {"merge": "pull_request_merged",
                             "open": "pull_request_opened",
                             "update": "pull_request_updated",
                             "close": "pull_request_closed",
                             "reopen": "pull_request_opened"},
        },
    },
    "gitee": {
        "webhook_action_map": {
            "issue": {"assign": "issue_assigned", "unassign": "issue_assigned",
                      "label": "issue_labeled", "unlabel": "issue_labeled",
                      "edit": "issue_updated", "reopen": "issue_reopened"},
            "merge_request": {"merge": "pull_request_merged"},
        },
    },
}
_DEFAULT_WEBHOOK_PATHS = {
    "webhook_body_paths": DEFAULT_BODY_PATHS,
    "webhook_content_key_paths": DEFAULT_CONTENT_KEY_PATHS,
    "webhook_redact_keys": DEFAULT_REDACT_KEYS,
}
_DEFAULT_OBJECT_FAMILY = {
    "gitcode": ({"path": "object_attributes.noteable_type", "equals": "MergeRequest"},),
    "gitlab": ({"path": "object_attributes.noteable_type", "equals": "MergeRequest"},),
    "github": ("issue.pull_request",),
    "gitee": ({"path": "object_attributes.noteable_type", "equals": "MergeRequest"},
              {"path": "noteable_type", "equals": "MergeRequest"}),
}
_DEFAULT_CARDS_RAW.setdefault("gitee", {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_dialect": "gitee_v5", "pr_head_filter": "bare_ref",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
    "issue_write_form": "owner_param", "branch_create_form": "form",
    "create_repo_options": True,
    "pat_create_url": "https://gitee.com/profile/personal_access_tokens",
    "brand_color": "#C71D23",
    "token_storage_field": "", "webhook_token_field": "",
    "webhook_secret_mode": "token_compare",
    "invite_permission": "admin",
    "maintainer_roles": ("admin", "maintain", "maintainer"),
})
for _p, _raw in _DEFAULT_CARDS_RAW.items():
    _raw.setdefault("webhook_action_map",
                    _DEFAULT_WEBHOOK_DECLARATIONS.get(_p, {}).get("webhook_action_map", {}))
    for _k, _v in _DEFAULT_WEBHOOK_PATHS.items():
        _raw.setdefault(_k, _v)
    _raw.setdefault("webhook_object_family_paths", _DEFAULT_OBJECT_FAMILY.get(_p, []))
del _p, _raw

_CACHE: dict[str, PlatformCard] = {}
_cache_lock = threading.Lock()
_cache_ts: float = 0.0
_CACHE_TTL = 300.0
_degraded_reason: str = ""
_loaded = False


def _repo_root(start: str) -> str:
    cur = os.path.dirname(os.path.abspath(start))
    while cur and cur != "/":
        if os.path.isdir(os.path.join(cur, "configs")) or os.path.isdir(os.path.join(cur, "scripts")):
            return cur
        cur = os.path.dirname(cur)
    return os.path.dirname(os.path.abspath(start))

_CONFIGS_DIR = os.path.join(_repo_root(__file__), "configs", "platforms")


def _builtin_raws_from_dir(dir_path: str) -> "dict[str, dict]":
    import dataclasses as _dc
    import glob as _glob
    import json as _json
    valid_fields = {f.name for f in _dc.fields(PlatformCard)}
    raws = {}
    for path in sorted(_glob.glob(os.path.join(dir_path, "*.json"))):
        provider = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path, encoding="utf-8") as f:
                raw = _json.load(f) or {}
        except Exception as e:
            log.error(f"platform_card: 配置文件解析失败 {path}: {e}（整卡拒绝）")
            continue
        card_raw = {k: v for k, v in raw.items() if not str(k).startswith("_")}
        unknown = set(card_raw.keys()) - valid_fields
        if unknown:
            log.error(f"platform_card: {provider} 配置文件含未知键 {sorted(unknown)} "
                      f"（合法键=PlatformCard 字段），整卡拒绝——修文件或扩展 Builder")
            continue
        try:
            build_platform_card(provider, card_raw)
            raws[provider] = card_raw
        except PlatformCardError as e:
            log.error(f"platform_card: {provider} 卡构建失败: {e}（整卡拒绝）")
    return raws


_TABLE_SKIP = {"id", "provider", "source", "config_hash", "created_at", "updated_at", "enabled"}
_PLATFORM_CARD_COLUMNS = (
    "provider", "name", "dialect", "host", "scheme", "pr_web_path", "api_base", "api_auth", "webhook_path",
    "event_header", "webhook_verify", "webhook_dialect",
    "webhook_secret_mode", "webhook_path_b",
    "pr_head_filter", "clone_auth",
    "issue_write_form", "branch_create_form", "create_repo_options", "issue_search",
    "git_tree_family",
    "pr_comment_endpoint", "pr_labels_via_issues", "workflows_write", "legacy_token_symbol",
    "pat_create_url", "token_storage_field", "webhook_token_field", "bot_username",
    "bot_token_status", "bot_checked_at", "owner_fallback", "download_base",
    "user_images_base", "brand_color", "ca_bundle",
    "webhook_action_map", "webhook_body_paths", "webhook_content_key_paths",
    "webhook_redact_keys", "webhook_object_family_paths",
    "webhook_sig_header", "webhook_sig_prefix", "webhook_create_form",
    "owner_is_namespace", "clone_url_template",
)


def _table_source() -> "object":
    from src.domains.runtime.vcs.card_sources import OwnerTableCardSource

    return OwnerTableCardSource(skip_columns=_TABLE_SKIP)


def _server_source() -> "object":
    from src.domains.runtime.vcs.card_sources import ServerContractCardSource

    return ServerContractCardSource()


def row_to_card_raw(row: dict) -> dict:
    from src.domains.runtime.vcs.card_projection import row_to_card_raw as _impl

    return _impl(row, _PLATFORM_CARD_COLUMNS, _TABLE_SKIP)


def _raws_from_table() -> dict:
    return _table_source().raws()


def builtin_cards_from_dir(dir_path: str) -> "dict[str, PlatformCard]":
    return {p: build_platform_card(p, raw)
            for p, raw in _builtin_raws_from_dir(dir_path).items()}


def _build_cards(include_overrides: bool = True) -> "dict[str, PlatformCard]":
    from src.domains.runtime.vcs.card_sources import (
        CardOverridesSource,
        ServerContractCardSource,
        default_assembler,
    )

    _ov_source = None
    if include_overrides:
        from src.domains.mgmt import public as _mgmt_public
        from src.domains.runtime.vcs.card_overrides import META_KEY as _OV_KEY

        _ov_source = CardOverridesSource(
            lambda: _mgmt_public.get_meta_value(_OV_KEY) or "")

    assembler = default_assembler(
        _CONFIGS_DIR,
        _builtin_raws_from_dir,
        _DEFAULT_CARDS_RAW,
        table_source=_table_source(),
        server_source=ServerContractCardSource(),
        overrides_source=_ov_source,
    )
    global _degraded_reason
    cards = assembler.build(builder=build_platform_card, error_type=PlatformCardError)
    _degraded_reason = assembler.last_degraded
    if _ov_source is not None:
        _warn_stale_overrides_once()
    if _degraded_reason:
        log.warning(f"platform_card: 装配降级 reason={_degraded_reason}"
                    "（取卡通道异常时不会退化成「平台未注册」）")
    return cards


_STALE_OVERRIDE_WARNED = False


def _warn_stale_overrides_once() -> None:
    global _STALE_OVERRIDE_WARNED
    if _STALE_OVERRIDE_WARNED:
        return
    try:
        from src.domains.mgmt import public as _mgmt_public
        from src.domains.runtime.vcs.card_overrides import META_KEY, CardOverrides

        ov = CardOverrides.from_json(_mgmt_public.get_meta_value(META_KEY) or "")
        if not ov.by_provider:
            return
        stale = ov.stale_providers(lambda p: base_platform_card(p))
        if stale:
            _STALE_OVERRIDE_WARNED = True
            log.warning("platform_card: meta 覆盖层存在与文件卡等价的残留 "
                        f"{stale}——会在管理面下次保存时自动清理；"
                        "如需立即清理，重新保存一次该平台卡即可")
    except Exception as e:
        log.debug(f"stale override check skipped: {e}")


def _load_cards() -> None:
    global _loaded, _cache_ts
    if _loaded and (time.time() - _cache_ts < _CACHE_TTL):
        return
    cards = _build_cards()
    with _cache_lock:
        _CACHE.clear()
        _CACHE.update(cards)
        _loaded = True
        _cache_ts = time.time()


def invalidate_platform_card_cache() -> None:
    global _loaded
    with _cache_lock:
        _loaded = False
    log.info("platform card cache invalidated")


def platform_card_degraded_reason() -> str:
    return _degraded_reason


def base_platform_card(provider: str) -> "PlatformCard | None":
    if not provider:
        return None
    return (_build_cards(include_overrides=False) or {}).get(provider)


def get_platform_card(provider: str) -> "PlatformCard | None":
    if not provider:
        return None
    _load_cards()
    return _CACHE.get(provider)


def list_vcs_platforms() -> list[str]:
    _load_cards()
    return sorted(_CACHE.keys())


def platform_gates_workflow_write(provider: str) -> bool:
    try:
        card = get_platform_card(provider)
    except Exception as e:
        log.debug(f"workflow gate card read failed {provider}: {e}")
        return False
    if card is None:
        return False
    return not bool(card.workflows_write)


def display_name_for_repo_key(repo_key: str) -> str:
    provider = parse_repo_key(repo_key or "")[0]
    try:
        card = get_platform_card(provider)
        if card is not None:
            return card.name or provider
    except Exception:
        pass
    return provider or "unknown"


def host_for_repo_key(repo_key: str) -> str:
    provider = parse_repo_key(repo_key or "")[0]
    try:
        card = get_platform_card(provider)
        if card is not None:
            return card.host or provider
    except Exception:
        pass
    return f"{provider}.com" if provider else ""
