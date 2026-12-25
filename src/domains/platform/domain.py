from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntFlag


class ChannelType(str, Enum):
    OAUTH2 = "oauth2"
    OIDC = "oidc"
    SAML = "saml"


class TokenStatus(str, Enum):
    OK = "ok"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


@dataclass
class OAuthChannel:

    provider: str
    name: str = ""
    type: str = ChannelType.OAUTH2.value
    auth_url: str = ""
    token_url: str = ""
    user_url: str = ""
    emails_endpoint: str = ""
    scope: str = ""
    pkce_enabled: bool = False
    id_field: str = "id"
    login_field: str = "login"
    name_field: str = "name"
    avatar_field: str = ""
    redirect_uri: str = ""
    brand_color: str = ""
    accept_header: str = ""
    repo_links: list[dict] = field(default_factory=list)
    enabled: bool = True

    def is_pkce_enabled(self) -> bool:
        return bool(self.pkce_enabled)


@dataclass
class RepoPlatform:

    provider: str
    name: str = ""
    dialect: str = ""
    host: str = ""
    api_base: str = ""
    api_auth: str = ""
    webhook_path: str = ""
    event_header: str = ""
    webhook_verify: str = ""
    webhook_dialect: str = ""
    pr_head_filter: str = ""
    clone_auth: str = ""
    create_repo_options: bool = False
    issue_search: bool = False
    enabled: bool = True

    def supports_webhook_dialect(self, dialect: str) -> bool:
        return bool(self.webhook_dialect) and self.webhook_dialect == dialect


@dataclass
class ChannelRepoLink:

    oauth_provider: str
    repo_provider: str


@dataclass
class UserRepoPlatformLink:

    user_id: str
    repo_provider: str
    linked_at: str = ""
    revoked_at: str = ""
    revoked_reason: str = ""

    def link(self, now: str = "") -> None:
        if not self.linked_at:
            self.linked_at = now
        self.revoked_at = ""
        self.revoked_reason = ""

    def revoke(self, now: str = "", reason: str = "") -> None:
        self.revoked_at = now
        self.revoked_reason = reason

    @property
    def active(self) -> bool:
        return not self.revoked_at
