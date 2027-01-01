from __future__ import annotations

from sqlalchemy import Column, Integer, Text, UniqueConstraint, VARCHAR, text

from src.kernel.persistence.base import Base
from src.kernel.persistence.masking import masked_repr


class OAuthChannelModel(Base):

    __tablename__ = "grape_t_oauth_channels"
    __table_args__ = {"extend_existing": True}

    id = Column(VARCHAR(36), primary_key=True)
    provider = Column("provider", Text, nullable=False, unique=True)
    name = Column("name", Text, default="")
    type = Column("type", Text, default="oauth2")
    auth_url = Column("auth_url", Text, default="")
    token_url = Column("token_url", Text, default="")
    user_url = Column("user_url", Text, default="")
    emails_endpoint = Column("emails_endpoint", Text, default="")
    scope = Column("scope", Text, default="")
    pkce_enabled = Column("pkce_enabled", Integer, default=0)
    id_field = Column("id_field", Text, default="id")
    login_field = Column("login_field", Text, default="login")
    name_field = Column("name_field", Text, default="name")
    avatar_field = Column("avatar_field", Text, default="")
    redirect_uri = Column("redirect_uri", Text, default="")
    brand_color = Column("brand_color", Text, default="")
    accept_header = Column("accept_header", Text, default="")
    client_id_enc = Column("client_id_enc", Text, default="")
    client_secret_enc = Column("client_secret_enc", Text, default="")
    repo_links_json = Column("repo_links_json", Text, default="[]")
    source = Column("source", Text, default="config")
    config_hash = Column("config_hash", Text, default="")
    enabled = Column("enabled", Integer, default=1)
    created_at = Column("created_at", Text, server_default=text("datetime(\'now\')"))
    updated_at = Column("updated_at", Text, server_default=text("datetime(\'now\')"))

    def __repr__(self):
        return masked_repr(self)


class RepoPlatformModel(Base):

    __tablename__ = "grape_t_repo_platforms"
    __table_args__ = {"extend_existing": True}

    id = Column(VARCHAR(36), primary_key=True)
    provider = Column("provider", Text, nullable=False, unique=True)
    name = Column("name", Text, default="")
    dialect = Column("dialect", Text, default="")
    host = Column("host", Text, default="")
    scheme = Column("scheme", Text, default="")
    pr_web_path = Column("pr_web_path", Text, default="")
    api_base = Column("api_base", Text, default="")
    api_auth = Column("api_auth", Text, default="")
    webhook_path = Column("webhook_path", Text, default="")
    event_header = Column("event_header", Text, default="")
    webhook_verify = Column("webhook_verify", Text, default="")
    webhook_dialect = Column("webhook_dialect", Text, default="")
    webhook_secret_mode = Column("webhook_secret_mode", Text, default="")
    webhook_path_b = Column("webhook_path_b", Integer, default=0)
    pr_head_filter = Column("pr_head_filter", Text, default="")
    clone_auth = Column("clone_auth", Text, default="")
    issue_write_form = Column("issue_write_form", Text, default="")
    branch_create_form = Column("branch_create_form", Text, default="")
    create_repo_options = Column("create_repo_options", Integer, default=0)
    issue_search = Column("issue_search", Integer, default=0)
    git_tree_family = Column("git_tree_family", Text, default="")
    pr_comment_endpoint = Column("pr_comment_endpoint", Text, default="")
    pr_labels_via_issues = Column("pr_labels_via_issues", Integer, default=0)
    workflows_write = Column("workflows_write", Integer, default=0)
    legacy_token_symbol = Column("legacy_token_symbol", Text, default="")
    pat_create_url = Column("pat_create_url", Text, default="")
    token_storage_field = Column("token_storage_field", Text, default="")
    webhook_token_field = Column("webhook_token_field", Text, default="")
    bot_username = Column("bot_username", Text, default="")
    bot_token_enc = Column("bot_token_enc", Text, default="")
    bot_token_status = Column("bot_token_status", Text, default="unknown")
    bot_checked_at = Column("bot_checked_at", Text, default="")
    owner_fallback = Column("owner_fallback", Integer, default=0)
    download_base = Column("download_base", Text, default="")
    user_images_base = Column("user_images_base", Text, default="")
    brand_color = Column("brand_color", Text, default="")
    ca_bundle = Column("ca_bundle", Text, default="")
    webhook_action_map = Column("webhook_action_map", Text, default="")
    webhook_body_paths = Column("webhook_body_paths", Text, default="")
    webhook_content_key_paths = Column("webhook_content_key_paths", Text, default="")
    webhook_redact_keys = Column("webhook_redact_keys", Text, default="")
    webhook_object_family_paths = Column("webhook_object_family_paths", Text, default="")
    # 跨平台能力位（Gitea/ADO 批次）：验签头名/前缀、建钩子报文形态。
    # 落列而不是只留在文件卡，是为了 importer 不整条拒绝（它按列名校验），
    # 同时表驱动部署也能读到；旧行缺值由 card_sources._CARD_EXTENSION_FIELDS 回落文件卡。
    webhook_sig_header = Column("webhook_sig_header", Text, default="")
    webhook_sig_prefix = Column("webhook_sig_prefix", Text, default="")
    webhook_create_form = Column("webhook_create_form", Text, default="")
    owner_is_namespace = Column("owner_is_namespace", Text, default="")
    clone_url_template = Column("clone_url_template", Text, default="")
    source = Column("source", Text, default="config")
    config_hash = Column("config_hash", Text, default="")
    enabled = Column("enabled", Integer, default=1)
    created_at = Column("created_at", Text, server_default=text("datetime(\'now\')"))
    updated_at = Column("updated_at", Text, server_default=text("datetime(\'now\')"))

    def __repr__(self):
        return masked_repr(self)



class ChannelRepoLinkModel(Base):

    __tablename__ = "grape_t_channel_repo_link"
    __table_args__ = (
        UniqueConstraint("oauth_provider", "repo_provider", name="uq_channel_repo_link"),
        {"extend_existing": True},
    )

    id = Column(VARCHAR(36), primary_key=True)
    oauth_provider = Column("oauth_provider", Text, nullable=False)
    repo_provider = Column("repo_provider", Text, nullable=False)
    source = Column("source", Text, default="derived")
    config_hash = Column("config_hash", Text, default="")
    created_at = Column("created_at", Text, server_default=text("datetime(\'now\')"))
    updated_at = Column("updated_at", Text, server_default=text("datetime(\'now\')"))


class UserRepoPlatformLinkModel(Base):

    __tablename__ = "grape_t_user_repo_platform_link"
    __table_args__ = (
        UniqueConstraint("user_id", "repo_provider", name="uq_user_repo_platform_link"),
        {"extend_existing": True},
    )

    id = Column(VARCHAR(36), primary_key=True)
    user_id = Column("user_id", Text, nullable=False)
    repo_provider = Column("repo_provider", Text, nullable=False)
    linked_at = Column("linked_at", Text, default="")
    revoked_at = Column("revoked_at", Text, default="")
    revoked_reason = Column("revoked_reason", Text, default="")
    created_at = Column("created_at", Text, server_default=text("datetime(\'now\')"))
    updated_at = Column("updated_at", Text, server_default=text("datetime(\'now\')"))
