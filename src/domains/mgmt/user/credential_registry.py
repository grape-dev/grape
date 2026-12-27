from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CredentialTypeSpec:

    key: str
    scope: str
    fields: tuple
    description: str
    storage_mode: str = "encrypted"
    deprecated: bool = False



_CLOUD_SPECS = (
    CredentialTypeSpec(
        key="huawei_cloud",
        scope="user",
        fields=(("ak", True, True), ("sk", True, True)),
        description="华为云 AK/SK（settings.py update_credentials / devstage.py 写入；"
                    "runtime/service.py _collect_server_env 注入 HUAWEICLOUD_SDK_AK/SK）",
    ),
    CredentialTypeSpec(
        key="codearts",
        scope="user",
        fields=(("ak", True, True), ("sk", True, True)),
        description="CodeArts AK/SK（settings.py update_credentials 写入；"
                    "注入 CODEARTS_CLI_AK/SK）",
    ),
)

_PAT_FIELDS = (
    ("token", True, True),
    ("expires_at", False, False),
    ("expires_source", False, False),
)


def _known_platforms() -> tuple:
    try:
        from src.domains.runtime.public import list_vcs_platforms
        return tuple(sorted(set(list_vcs_platforms()) | {"gitcode", "github"}))
    except Exception:
        return ("gitcode", "github", "gitlab", "gitee")


def _pat_specs() -> tuple:
    known = _known_platforms()
    return tuple(
        CredentialTypeSpec(
            key=f"{p}_pat",
            scope="user",
            fields=_PAT_FIELDS,
            description=f"{p} 用户 PAT（settings.py platform_tokens 写入；"
                        f"token_resolver UserToken 级 PAT 优先链消费，P-3A）",
        )
        for p in known
    )


_PAT_SPECS = _pat_specs()


def _is_dynamic_pat(key: str) -> bool:
    if not key.endswith("_pat"):
        return False
    platform = key[: -len("_pat")]
    if not platform:
        return False
    try:
        from src.domains.runtime.public import get_platform_card
        return get_platform_card(platform) is not None
    except Exception:
        return platform in _known_platforms()


def _oauth_specs() -> tuple:
    known = _known_platforms()
    return tuple(
        CredentialTypeSpec(
            key=f"{p}_oauth",
            scope="user",
            fields=(("access_token", True, True), ("refresh_token", False, True),
                    ("fetched_at", False, False), ("token_expires_at", False, False)),
            description=f"{p} OAuth 快照副本（D100 清退：权威=external_identities；"
                        f"写路径已拒绝，存量行冻结）",
            deprecated=True,
        )
        for p in known
    )


_OAUTH_SPECS = _oauth_specs()



_REPO_SPECS = (
    CredentialTypeSpec(
        key="bot",
        scope="repo",
        fields=(),
        description="仓库 bot token（grape_t_repo_credentials 唯一权威；D99 值域归一）",
    ),
    CredentialTypeSpec(
        key="webhook",
        scope="repo",
        fields=(),
        description="仓库 webhook token/secret（D99 值域归一）",
    ),
)



_SYSTEM_SPECS = (
    CredentialTypeSpec(
        key="oauth_client",
        scope="system",
        fields=(("client_id", True, False), ("client_secret", True, True)),
        description="OAuth 应用凭据（现存量：meta 表 oauth_<p>_client_id/secret 明文"
                    "+ oauth-providers.json 双写——A1，迁移待触发：OAuth client "
                    "运行时管理页立项）",
    ),
    CredentialTypeSpec(
        key="vlm_api_key",
        scope="system",
        fields=(),
        description="VLM(opengw) API key（现存量：env VLM_API_KEY > configs/"
                    "vlm-config.json——A2，迁移待触发：VLM 配置运行时变更需求）",
    ),
    CredentialTypeSpec(
        key="obs_aksk",
        scope="system",
        fields=(("ak", True, True), ("sk", True, True)),
        description="华为云 OBS AK/SK（现存量：env OBS_ACCESS_KEY/SECRET_KEY——A3，"
                    "迁移待触发；华为云 ECS 部署终态=IAM 委托，不经本表）",
    ),
    CredentialTypeSpec(
        key="resend_api_key",
        scope="system",
        fields=(),
        description="RESEND 邮件 API key（现存量：env RESEND_API_KEY——A4，"
                    "迁移待触发：邮件配置管理页立项）",
    ),
    CredentialTypeSpec(
        key="admin_beta_api_key",
        scope="system",
        fields=(),
        description="admin beta 申请 API key（现存量：env ADMIN_BETA_APPLY_API_KEY"
                    "——A4，迁移待触发同上）",
    ),
    CredentialTypeSpec(
        key="test_probe",
        scope="system",
        fields=(),
        description="D100 批 1 测试探针（UC42⑥ 门面五入口实测载体；"
                    "生产零消费，永不迁移）",
    ),
)



SPECS: tuple = _CLOUD_SPECS + _PAT_SPECS + _OAUTH_SPECS + _REPO_SPECS + _SYSTEM_SPECS

_BY_KEY: dict = {s.key: s for s in SPECS}


def lookup(key: str) -> CredentialTypeSpec | None:
    if not key:
        return None
    spec = _BY_KEY.get(key)
    if spec is not None:
        return spec
    if _is_dynamic_pat(key):
        return CredentialTypeSpec(
            key=key,
            scope="user",
            fields=_PAT_FIELDS,
            description=f"动态 PAT（platform_card 平台在册派生：{key}）",
        )
    return None


def is_deprecated(key: str) -> bool:
    spec = lookup(key)
    return bool(spec and spec.deprecated)


def known_keys(scope: str | None = None) -> tuple:
    if scope is None:
        return tuple(s.key for s in SPECS)
    return tuple(s.key for s in SPECS if s.scope == scope)


def validate_fields(key: str, config: dict) -> tuple:
    spec = lookup(key)
    if spec is None or not spec.fields:
        return True, ()
    missing = tuple(item[0] for item in spec.fields
                    if item[1] and not (config or {}).get(item[0]))
    return (not missing), missing


def sensitive_fields(key: str) -> tuple:
    spec = lookup(key)
    if spec is None or not spec.fields:
        return ()
    return tuple(item[0] for item in spec.fields if item[2])


def storage_mode_of(key: str) -> str:
    spec = lookup(key)
    return spec.storage_mode if spec else "encrypted"
