from __future__ import annotations

from sqlalchemy import Column, Integer, Text, String, VARCHAR, UniqueConstraint
from sqlalchemy.orm import Mapped

from src.kernel.persistence.base import Base
from src.kernel.persistence.masking import masked_repr


class AccountModel(Base):
    __tablename__ = "grape_accounts"
    __table_args__ = {"extend_existing": True}

    id: Mapped[str] = Column(String(36), primary_key=True)
    username: Mapped[str] = Column("username", String(64), nullable=False, unique=True)
    email: Mapped[str] = Column("email", String(255), nullable=True)
    email_source: Mapped[str] = Column("email_source", String(16), nullable=True)
    password_hash: Mapped[str] = Column("password_hash", Text, nullable=False, default="")
    nickname: Mapped[str] = Column("nickname", String(128), default="")
    avatar_url: Mapped[str] = Column("avatar_url", String(512), default="")
    status: Mapped[int] = Column("status", Integer, default=1)
    token_version: Mapped[int] = Column("token_version", Integer, default=0)
    email_verified: Mapped[int] = Column("email_verified", Integer, default=0)
    email_is_placeholder: Mapped[int] = Column("email_is_placeholder", Integer, default=0)
    created_by_oauth: Mapped[int] = Column("created_by_oauth", Integer, default=0)
    last_active_at: Mapped[str] = Column("last_active_at", Text, nullable=True)
    last_login_at: Mapped[str] = Column("last_login_at", Text, nullable=True)
    created_at: Mapped[str] = Column("created_at", Text, default="")
    updated_at: Mapped[str] = Column("updated_at", Text, default="")

    def __repr__(self):
        return masked_repr(self)


class ExternalIdentityModel(Base):
    __tablename__ = "external_identities"
    __table_args__ = {"extend_existing": True}

    id: Mapped[str] = Column(String(36), primary_key=True)
    grape_user_id: Mapped[str] = Column("grape_user_id", String(36), nullable=False)
    provider: Mapped[str] = Column("provider", String(32), nullable=False)
    external_id: Mapped[str] = Column("external_id", String(128), nullable=False)
    external_login: Mapped[str] = Column("external_login", String(128), default="")
    external_name: Mapped[str] = Column("external_name", String(128), default="")
    external_avatar: Mapped[str] = Column("external_avatar", String(512), default="")
    access_token: Mapped[str] = Column("access_token", Text, default="")
    refresh_token: Mapped[str] = Column("refresh_token", Text, default="")
    token_expires_at: Mapped[str] = Column("token_expires_at", Text, default="")
    metadata_json: Mapped[str] = Column("metadata", Text, default="{}")
    status: Mapped[int] = Column("status", Integer, default=1)
    unbound_at: Mapped[str] = Column("unbound_at", Text, nullable=True)
    created_at: Mapped[str] = Column("created_at", Text, default="")
    updated_at: Mapped[str] = Column("updated_at", Text, default="")

    def __repr__(self):
        return masked_repr(self)


class UserCredentialModel(Base):
    __tablename__ = "user_credentials"
    __table_args__ = {"extend_existing": True}

    id: Mapped[str] = Column("id", String(36), default="")
    user_id: Mapped[str] = Column("user_id", String(36), primary_key=True)
    provider: Mapped[str] = Column("provider", Text, primary_key=True)
    kind: Mapped[str] = Column("kind", Text, nullable=False, primary_key=True, default="")
    config_json: Mapped[str] = Column("config_json", Text, nullable=False, default="{}")
    created_at: Mapped[str] = Column("created_at", Text, default="")
    updated_at: Mapped[str] = Column("updated_at", Text, default="")

    def __repr__(self):
        return masked_repr(self)


class ManagedRepoModel(Base):
    __tablename__ = "managed_repos"
    __table_args__ = {"extend_existing": True}

    repo_key: Mapped[str] = Column("repo_key", Text, primary_key=True)
    repo_owner: Mapped[str] = Column("repo_owner", Text, nullable=False)
    repo_name: Mapped[str] = Column("repo_name", Text, nullable=False)
    full_name: Mapped[str] = Column("full_name", Text, nullable=False)
    webhook_id: Mapped[int] = Column("webhook_id", Integer, default=0)
    dev_scene: Mapped[str] = Column("dev_scene", Text, default="")
    host_status: Mapped[str] = Column("host_status", Text, default="")
    bot_gitcode_token: Mapped[str] = Column("bot_gitcode_token", Text, default="")
    gitcode_webhook_token: Mapped[str] = Column("gitcode_webhook_token", Text, default="")
    bot_username: Mapped[str] = Column("bot_username", Text, default="")
    host_user_id: Mapped[str] = Column("host_user_id", String(36), default="")
    webhook_secret: Mapped[str] = Column("webhook_secret", Text, default="")
    created_at: Mapped[str] = Column("created_at", Text, default="")
    bot_github_token: Mapped[str] = Column("bot_github_token", Text, default="")
    github_webhook_token: Mapped[str] = Column("github_webhook_token", Text, default="")
    scene_recommend_config: Mapped[str] = Column("scene_recommend_config", Text, default="")
    is_admin: Mapped[int] = Column("is_admin", Integer, default=0)
    bot_token_status: Mapped[str] = Column("bot_token_status", Text, default="")
    host_vcs_username: Mapped[str] = Column("host_vcs_username", Text, default="")
    deploy_url: Mapped[str] = Column("deploy_url", String(512), default="")
    org_id: Mapped[str] = Column("org_id", Text, default="")


    def __repr__(self):
        return masked_repr(self)


class RepoCredentialModel(Base):
    __tablename__ = "grape_t_repo_credentials"
    id: Mapped[str] = Column("id", VARCHAR(256), primary_key=True)
    repo_key: Mapped[str] = Column("repo_key", Text, nullable=False)
    cred_type: Mapped[str] = Column("cred_type", Text, nullable=False)
    value: Mapped[str] = Column("value", Text, nullable=False, default="")
    updated_at: Mapped[str] = Column("updated_at", Text, nullable=False, default="")
    __table_args__ = (
        UniqueConstraint("repo_key", "cred_type", name="uq_rc_repo_credtype"),
        {"extend_existing": True},
    )

    def __repr__(self):
        return masked_repr(self)
