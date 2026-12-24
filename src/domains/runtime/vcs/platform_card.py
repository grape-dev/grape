from __future__ import annotations

import json
import os
import re
import time
import threading
from dataclasses import dataclass, field

from src.kernel.config import log
# F-C（Issue #5302）：webhook 归一化声明位的默认值只有一份（card_defaults），
# canonical 出口与平台卡 Builder 共用，避免两处各自维护而相互漂移。
from src.kernel.repo_key import parse_repo_key

from src.domains.runtime.vcs.card_defaults import (  # noqa: E402
    DEFAULT_BODY_PATHS,
    DEFAULT_CONTENT_KEY_PATHS,
    DEFAULT_OBJECT_FAMILY_PATHS,
    DEFAULT_REDACT_KEYS,
    NON_EVENT_TYPE_VALUES,
)


_VALID_DIALECTS = ("github", "gitlab")
_VALID_API_AUTH = {"query_token", "bearer_header", "token_header", "private_token"}
_VALID_ISSUE_WRITE_FORM = {"repo_path", "owner_param"}
_VALID_BRANCH_CREATE_FORM = {"form", "refs_sha"}
_VALID_WEBHOOK_VERIFY = ("hmac", "token_compare")
_VALID_WEBHOOK_DIALECTS = ("github_web", "gitee_v5", "gitlab_v4")
_VALID_CLONE_AUTH = ("x_access_token", "oauth2", "basic_password")

_PROVIDER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# host 为裸主机名（可带合法端口），不含 scheme/路径/内嵌凭据。
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")


@dataclass(frozen=True)
class PlatformCard:

    provider: str
    name: str
    dialect: str
    host: str
    webhook_path: str
    event_header: str
    api_base: str
    # 必须显式声明（不按 dialect 派生——同为 github API 方言的 gitcode/gitee webhook
    # 形态实为 v5，派生会静默换家族）；未声明时托管消费侧 fail-closed（D105-17 冻结
    api_auth: str
    webhook_verify: str = "hmac"
    webhook_dialect: str = ""
    # webhook 鉴权是否走路径 B（用户 token + 随机密钥）。方言安全要求（gitlab_v4：
    # PAT 经 X-Gitlab-Token 会外泄）与迁移中的平台（gitcode）在卡构建时统一派生，
    # 调用点只读本字段，不各自写 provider/dialect 二元分支（provider 中立门禁）。
    webhook_path_b: bool = False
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
    # D105-19：平台默认 workflows 写权限（三态回退位，替代 provider=="github" 硬分派）。
    # github=False（App token 无 workflow scope，push 前删 .github/workflows）；其余平台 True。
    workflows_write: bool = True
    create_repo_options: bool = False
    # 空=使用系统 CA；改卡即生效，不引入环境变量。
    clone_auth: str = "x_access_token"
    token_env: str = ""
    bot_username: str = ""
    user_images_base: str = ""
    download_base: str = ""
    # Web/API 协议（http/https）；空=按 api_base/download_base 派生（保留旧行为）。
    scheme: str = ""
    # PR/MR 网页路径段（如 merge_requests / pulls / -/merge_requests）；空按方言派生。
    pr_web_path: str = ""
    ca_bundle: str = ""
    # =存量 github 语义；bare_ref=裸分支名——gitcode 实弹实测：owner:ref 形态返回空
    # 列表、裸 ref 命中，gitee v5 同家族口径）。发错形态=服务端过滤成空→branch_guard
    # fail-open 守卫失效，故形态进卡不按 dialect 猜。
    issue_search: bool = False
    issue_write_form: str = "repo_path"
    branch_create_form: str = "form"
    pr_head_filter: str = "owner_ref"
    # 2026-11-13 if/else 收口：仓库 token 统一读链补充回落能力位（见 build 卡注释）
    owner_identity_token_fallback: bool = False
    # （小写下划线）。默认 None=键缺席 → _pflag 回退模块开关（存量行为零变化）；
    # 卡显式声明（含 False）优先。Builder 只接受 bool；管理面"能力"tab 经卡驱动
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
    # F4/D106 终态口径：空串=无物理列，仓库凭据唯一落点=grape_t_repo_credentials
    # （repo_key × cred_type 至多一行；契约见 configs/platforms/SCHEMA.md）
    # 代码侧不写平台名——deps.py 的兼容别名由本字段派生（模块级 __getattr__）。
    token_storage_field: str = ""
    webhook_token_field: str = ""
    session_token_field: str = ""
    global_bot_meta_key: str = ""
    global_bot_status_meta_key: str = ""
    pat_create_url: str = ""
    brand_color: str = ""
    legacy_token_symbol: str = ""
    # 台阶3：资源 API 声明化映射段（空=未声明，走 providers 模块回退）。
    # 形态见 _build_resources；github 系 REST 形态为缺省（新卡最少配置）。
    resources: dict = field(default_factory=dict)
    # D105-14 评审差距一：能力显式声明（可选）。空=未声明（存量四平台，
    # 走既有推断不限制）；非空=白名单，消费侧对未声明能力 fail-closed 显式拒绝。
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
        # code 可覆盖类属性：取卡通道不可用时传 platform_card_contract_unavailable，
        # 让上游按「修链路」而不是「配卡」分流（2026-11-21）。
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
    """缺失 pr_web_path 时的兼容缺省：GitLab 用方言，其余沿用 provider 模块能力位。"""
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
    """返回 (hostname, 显式端口, scheme 默认端口)。"""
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
    """自定义平台: 端点与卡片 host 的主机/端口是否不一致（HTTP 端点强校验）。"""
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


# D105-14 评审差距一：能力枚举（随卡驱动覆盖演进而扩充；新增须同步消费侧检查点）。
# 形态 "<resource>.<op>" 与 resources.rules 键同构 + 基础设施能力。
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
    # 覆盖一致性（仅对 "<resource>.<op>" 形态；基础设施能力不查 rules）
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
        # NON_EVENT_TYPE_VALUES（card_defaults.py）= event_types.py 未登记但归一化结果里
        # 合法出现的占位值（ping/tag_push/unknown），卡文件声明这些值不得被判非法。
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


# 覆盖层领域对象在 card_overrides.py（值对象 + 纯函数），表行投影在 card_projection.py。
# 这里保留同名薄壳：卡域的历史公开面（被 admin/测试直接引用），实现只此一份。
from src.domains.runtime.vcs.card_overrides import (  # noqa: E402
    CardOverrides as _CardOverrides,
    diff_card_fields as _diff_card_fields,
)


def card_field_overrides(submitted: dict, card: "PlatformCard") -> dict:
    return _diff_card_fields(submitted, card)


def apply_card_overrides(base_raws: dict, overrides: dict) -> None:
    _CardOverrides.from_mapping(overrides).apply_to(base_raws)


def build_platform_card(provider: str, raw: dict) -> PlatformCard:
    if not isinstance(provider, str):
        raise PlatformCardError(f"provider 名非法: {provider!r}")
    _validate_provider_name(provider)
    if not isinstance(raw, dict):
        raise PlatformCardError(f"{provider}: 配置必须是对象")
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
                # HTTP 明文边界必须同主机同端口，避免 Web 指 A、API 指 B。
                raise PlatformCardError(
                    f"{provider}: {field_name} 与 card host 不一致"
                    f"（http 端点必须同主机同端口）: host={host!r} "
                    f"endpoint_host={endpoint_host!r}")
            # HTTPS 反向代理/CDN 分域显式允许，仅记录告警（策略见 docs/issue-7910/spec.md）。
            log.warning(
                "platform card %s: %s host %r differs from card host %r",
                provider, field_name, endpoint_host, _hostname_only(host))
    # PAT/凭证创建页跟随最终端点实际协议（没有显式 scheme 时也要继承 api_base=http）。
    url_scheme = scheme_from_endpoints(api_base, download_base)
    api_auth = (raw.get("api_auth") or _dialect_default(dialect, "api_auth", host)
                or ("query_token" if dialect == "github" else "bearer_header"))
    if api_auth not in _VALID_API_AUTH:
        raise PlatformCardError(f"{provider}: api_auth 必须是 {'/'.join(_VALID_API_AUTH)}")
    webhook_verify = raw.get("webhook_verify", "hmac" if dialect == "github" else "token_compare")
    if webhook_verify not in _VALID_WEBHOOK_VERIFY:
        raise PlatformCardError(f"{provider}: webhook_verify 必须是 {'/'.join(_VALID_WEBHOOK_VERIFY)}")
    # D105-19：webhook 形态（github_web/gitee_v5）。必须卡显式声明——同为 github
    # API 方言的 gitcode/gitee webhook 形态实为 v5，从 dialect 派生会静默换家族，
    # 故不做缺省推导；未声明时托管消费侧 fail-closed（显式报错，不猜）。
    webhook_dialect = str(raw.get("webhook_dialect")
                          or _dialect_default(dialect, "webhook_dialect", host) or "")
    if webhook_dialect and webhook_dialect not in _VALID_WEBHOOK_DIALECTS:
        raise PlatformCardError(f"{provider}: webhook_dialect 必须是 {'/'.join(_VALID_WEBHOOK_DIALECTS)}: {webhook_dialect!r}")
    # webhook 路径 B 能力位（唯一定义源，provider 中立门禁 #5993）：gitlab_v4 方言
    # 恒走 B（PAT 会外泄）；gitcode 正在随机密钥迁移（Gitee 后续迁移时在此追加，
    # 或改由卡 raw 显式覆盖）。调用点只读 PlatformCard.webhook_path_b。
    webhook_path_b = bool(raw.get("webhook_path_b", False)) or (webhook_dialect == "gitlab_v4") \
        or (provider == "gitcode")
    # Issue #5993 能力位：gitee_v5 家族（gitcode/gitee）派生两项 webhook 能力——
    # 查询 401/404 可操作 502 详情 + 支持随机密钥轮换重建（v5 hooks 回显
    # password）。卡 raw 可显式覆盖（新平台复用 v5 家族时自动获得，非 v5 平台
    # 默认关闭）。调用点只读能力位（provider 中立门禁 #5993）。
    webhook_query_40x_detail = bool(raw.get("webhook_query_40x_detail", False)) \
        or (webhook_dialect == "gitee_v5")
    webhook_secret_rotation = bool(raw.get("webhook_secret_rotation", False)) \
        or (webhook_dialect == "gitee_v5")
    webhook_password_echo = bool(raw.get("webhook_password_echo", False)) \
        or (webhook_dialect == "gitee_v5")
    webhook_ping_selfheal = bool(raw.get("webhook_ping_selfheal", False)) \
        or (webhook_dialect == "github_web")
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
    # 2026-11-13 if/else 收口配套：仓库 token 统一读链的补充回落能力位。
    # true = 标准策略链（session→repo_bot→global→user(host_user_id)）全空后，
    # 再按仓库 owner 用户名查其该平台 identity token（D32-补丁语义下沉，
    # 原为 db.get_github_token 尾段专属回落）。新平台需要该语义时卡内声明即可，
    # 零代理/DB 层平台分支。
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
        webhook_path_b=webhook_path_b,
        webhook_query_40x_detail=webhook_query_40x_detail,
        webhook_secret_rotation=webhook_secret_rotation,
        webhook_password_echo=webhook_password_echo,
        webhook_ping_selfheal=webhook_ping_selfheal,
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
        # S40-S42：代理能力键上翻——键缺席 None（_pflag 回退模块开关，存量零变化），
        # 显式声明（含 False）优先。raw.get(...) or None 归一空串/缺省→None。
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
        # F4/D106（凭据存储终态化第一批）：token_storage_field / webhook_token_field
        # 显式 "" 被尊重（=无物理列，凭据只落 grape_t_repo_credentials 单表）；仅键缺席时
        # 才回退派生列名（gitcode/github 存量列语义）。契约见 configs/platforms/SCHEMA.md。
        token_storage_field=_explicit_or_default(raw, "token_storage_field", f"bot_{provider}_token"),
        webhook_token_field=_explicit_or_default(raw, "webhook_token_field", f"{provider}_webhook_token"),
        session_token_field=str(raw.get("session_token_field") or f"repo_{provider}_token"),
        global_bot_meta_key=str(raw.get("global_bot_meta_key") or f"global_bot_{provider}_token"),
        global_bot_status_meta_key=str(raw.get("global_bot_status_meta_key")
                                       or f"global_{provider}_bot_token_status"),
        # 方言默认优先：GitLab 17.0 起 PAT 页从 /profile/personal_access_tokens 迁到
        # /-/user_settings/personal_access_tokens（旧路由移除后是 404），gitcode/gitee 仍是
        # /profile/...，所以不能一个模板套所有方言。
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


# Issue #3580 复审：方言族默认值——自建实例只给 dialect + host 即可接入。
# 为什么只有 gitlab：该方言当前只有 gitlab_v4 一族 webhook（1:1 映射），按方言推导
# 不会换族；github 方言下 gitcode/gitee 实为 gitee_v5（D105-19 因此禁止推导）。
# 只补「键缺席」的字段，卡里显式给值一律优先（少数自建实例 API 前缀不同可覆盖）。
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
    """平台未显式配置 pat_create_url 时按方言/协议派生，不写死 provider。"""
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
        "user_images_base": "https://raw.gitcode.com/user-images",
        "download_base": "https://raw.gitcode.com",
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
    },
    "gitlab": {
        "name": "GitLab", "dialect": "gitlab", "host": "gitlab.com",
        "webhook_dialect": "gitlab_v4",
        "webhook_path": "/webhook/gitlab", "event_header": "X-Gitlab-Event",
        "api_base": "https://gitlab.com/api/v4", "api_auth": "private_token",
        "webhook_verify": "token_compare", "clone_auth": "oauth2",
        "download_base": "https://gitlab.com",
        # F4/D106：凭据存储终态化——gitlab 仓凭据只落 grape_t_repo_credentials，
        # 不再派生 managed_repos 物理列（gitee 同口径走 configs/platforms/gitee.json）。
        "token_storage_field": "", "webhook_token_field": "",
    },
}

# F-C（Issue #5302）：configs/platforms/*.json 只是「内置默认 + 首次种子」，
# 目录缺失时仍要能起卡（断言 22）。这里补齐代码内置默认的 webhook 声明位与
# gitee 卡——卡文件被移走后，已有平台行仍是事实源，但新库/无行时需要默认兜底。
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
# 建卡默认值不得写字面量：统一引用 card_defaults（唯一默认源），否则改一处
# 另一处会静默分叉（架构守护 PR #2854 A8）。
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
#: 最近一次装配是否降级（"" = 正常）。取值见 card_sources 的 degraded：
#: "contract_unavailable" / "contract_error" / "contract_empty"。
#: 与卡缓存同生命周期（_load_cards 每次重建都会覆盖），读它的人就是读卡的人。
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
# 契约列**镜像**（与 mgmt.public._PLATFORM_CARD_COLUMNS 同序，凭据列不出域）。
# F-C（Issue #5302）：webhook_* 五个声明位归平台行（卡文件只作默认/首次种子）。
# Issue #3632 起运行时不再用本清单做投影——列白名单只由 mgmt 契约/owner 原语
# 提供（避免第二份投影漂移）；此常量只作为静态锚点，供
# tests/runtime/test_platform_config_keys_accepted.py 校验两侧清单不漂移。
_PLATFORM_CARD_COLUMNS = (
"provider", "name", "dialect", "host", "scheme", "pr_web_path", "api_base", "api_auth", "webhook_path",
    "event_header", "webhook_verify", "webhook_dialect", "pr_head_filter", "clone_auth",
    "issue_write_form", "branch_create_form", "create_repo_options", "issue_search",
    "git_tree_family",
    "pr_comment_endpoint", "pr_labels_via_issues", "workflows_write", "legacy_token_symbol",
    "pat_create_url", "token_storage_field", "webhook_token_field", "bot_username",
    "bot_token_status", "bot_checked_at", "owner_fallback", "download_base",
    "user_images_base", "brand_color", "ca_bundle",
    "webhook_action_map", "webhook_body_paths", "webhook_content_key_paths",
    "webhook_redact_keys", "webhook_object_family_paths",
)
# 2026-11-14：凭据能力表已删除；这些字段只在平台卡文件里声明（见 configs/platforms/*.json）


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
        # A2：管理面覆盖层（meta `vcs_platform_overrides`）作为装配链最后一层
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
    except Exception as e:  # noqa: BLE001 - 诊断不影响读卡
        log.debug(f"stale override check skipped: {e}")


def _load_cards() -> None:
    global _loaded, _cache_ts
    if _loaded and (time.time() - _cache_ts < _CACHE_TTL):
        return
    # 构建阶段刻意不持锁：并发重建最多多读一次库（幂等结果），换来
    # 「_cache_lock 只在换缓存那一瞬持有，且期间绝不碰 DB」——这是消除
    # 与 session_manager.db_lock 反序死锁的结构性前提（见 _build_cards 注释）。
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
    """Issue #6174：该平台是否按凭据 scope 门禁 workflow 文件写（卡驱动，唯一判定）。

    取值自平台卡 ``workflows_write``（D105-18 既有位，语义即「平台默认是否允许写
    `.github/workflows`」）：``False`` = 平台默认不具备（凭据必须显式声明/探测到 scope
    才能推送），``True`` = 平台无此门禁（GitCode/Gitee 等实测无 workflow scope 概念）。

    消费侧（换券回执 / 推送预检 / 平台名不再出现在判定条件里）只读本函数，
    **禁止**再写 ``provider == "<平台名>"`` 或平台名集合。无卡/读卡异常 → ``False``
    （不误报阻断：Issue #4301 实测 89 个 gitcode/gitee 仓会因误判门禁被错误阻断）。
    """
    try:
        card = get_platform_card(provider)
    except Exception as e:  # noqa: BLE001 - 取卡通道故障不改变门禁判定（不误报）
        # QA 复审 Suggestion：吞异常必须留痕（debug 级即可，不改变判定、不刷屏）。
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
