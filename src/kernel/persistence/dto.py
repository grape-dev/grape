from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class AccountDTO:
    id: str
    username: str
    email: str = ""
    nickname: str = ""
    status: int = 1
    token_version: int = 0


@dataclass(frozen=True)
class IdentityDTO:
    id: str
    grape_user_id: str
    provider: str
    external_id: str
    external_login: str = ""
    external_name: str = ""
    external_avatar: str = ""
    access_token: str = ""
    refresh_token: str = ""
    token_expires_at: str = ""
    status: int = 1
    created_at: str = ""
    metadata_json: str = "{}"


@dataclass(frozen=True)
class UserCredentialDTO:
    user_id: str
    provider: str
    config_json: str = "{}"


@dataclass(frozen=True)
class ManagedRepoDTO:
    repo_key: str
    repo_owner: str
    repo_name: str
    full_name: str
    webhook_id: int = 0
    host_status: str = ""
    host_user_id: str = ""
    webhook_secret: str = ""
    org_id: str = ""
    bot_token_status: str = ""


@dataclass(frozen=True)
class RepoCredentialDTO:
    repo_key: str
    cred_type: str
    value: str


@dataclass(frozen=True)
class SystemCredentialDTO:
    id: str
    scope_type: str
    scope_id: str
    cred_type: str
    value: str = ""
    created_at: str = ""
    updated_at: str = ""
