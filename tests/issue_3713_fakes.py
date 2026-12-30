from __future__ import annotations

from dataclasses import dataclass, field


class FakeProvider:

    def __init__(self, user_tokens: dict | None = None, provider_name: str = "gitee"):
        self._users = dict(user_tokens or {})
        self._name = provider_name

    @property
    def provider_name(self) -> str:
        return self._name

    def token_storage_field(self) -> str:
        return f"bot_{self._name}_token"

    def webhook_token_field(self) -> str:
        return f"webhook_{self._name}_token"

    def session_token_field(self) -> str:
        return f"repo_{self._name}_token"

    def global_bot_meta_key(self) -> str:
        return f"global_bot_{self._name}_token"

    def global_bot_status_meta_key(self) -> str:
        return f"global_bot_{self._name}_token_status"

    def pat_create_url(self) -> str:
        return ""

    def fetch_user_token(self, username: str, user_id) -> str:
        return self._users.get(str(user_id), "")

    def verify_token(self, token: str) -> dict:
        raise RuntimeError("fake provider: verify_token 不联网")


@dataclass
class CredWorld:

    rc_value: str | None = None
    rc_undecryptable: bool = False
    rc_row_id: str = "cred-1"
    bot_status: str = ""               # managed_repos.bot_token_status（唯一过期来源）
    legacy_column: str = ""            # managed_repos.bot_<provider>_token 存量列
    global_bot: str = ""               # 全局 bot token
    global_bot_undecryptable: bool = False
    global_status: str = ""            # 全局 bot 过期标记
    host_user_id: str = ""             # 非空 = path-B（归属者托管）
    host_username: str = "owner-login"
    user_tokens: dict = field(default_factory=dict)


class FakePorts:

    def __init__(self, world: CredWorld):
        self._w = world

    def repo_bot_token_status_any(self, repo_key):
        return self._w.bot_status

    def set_repo_bot_token_status_any(self, repo_key, value):
        self._w.bot_status = value

    def repo_bot_username_any(self, repo_key):
        return self._w.host_username

    def repo_bot_token_from_legacy_column_any(self, repo_key, field):
        return self._w.legacy_column

    def get_repo_credential_meta(self, repo_key, cred_type):
        if self._w.rc_undecryptable:
            return {"value": "", "id": self._w.rc_row_id, "undecryptable": True}
        if self._w.rc_value is None:
            return None
        return {"value": self._w.rc_value, "id": self._w.rc_row_id,
                "undecryptable": False}

    def get_global_bot_token_for(self, provider_name):
        return "" if self._w.global_bot_undecryptable else self._w.global_bot

    def global_bot_token_source(self, provider_name):
        if self._w.global_bot_undecryptable:
            return "platform_row_undecryptable"
        if self._w.global_bot:
            return "platform_row"
        return "none"

    def global_bot_token_decrypt_failed(self, provider_name):
        return bool(self._w.global_bot_undecryptable)

    def get_global_bot_usernames_for(self, provider_name):
        return [self._w.host_username] if self._w.host_username else []

    def get_meta_value(self, key):
        return self._w.global_status

    def set_meta_value(self, key, value):
        self._w.global_status = value

    def invalidate_global_bot_cache(self):
        return None

    def get_host_user_id(self, repo_key):
        return self._w.host_user_id

    def repo_secret_decrypt(self, raw):
        return raw

    def decrypt(self, raw):
        return raw

    def credential_usage_log_insert_many(self, items):
        return list(items or [])

    def credential_usage_log_prune(self, *args, **kwargs):
        return 0

    def get_grape_account_by_id(self, uid):
        if self._w.host_user_id and str(uid) == str(self._w.host_user_id):
            return {"id": self._w.host_user_id, "username": self._w.host_username}
        return None

    def is_identity_expired(self, uid, provider_name):
        return False

    def stored_access_token_any(self, uid, provider_name):
        return self._w.user_tokens.get(str(uid), "")


def snapshot_ports() -> dict:
    from src.kernel.ports._base import bound_names, get_binding

    return {name: get_binding(name) for name in bound_names()}


def restore_ports(snapshot: dict) -> None:
    from src.kernel.ports._base import _bind_registry, bound_names, clear_bindings, get_binding

    current = {name: get_binding(name) for name in bound_names()}
    if current == snapshot:
        return
    clear_bindings()
    registry = _bind_registry()
    for name, impl in snapshot.items():
        registry.bind(name, impl, replace=True)


def install(monkeypatch, world: CredWorld) -> FakeProvider:
    from src.kernel.ports import accounts as accounts_port
    from src.kernel.ports import repos as repos_port
    from src.kernel.ports import tokens as tokens_port
    import src.kernel.token_resolver as tr
    import src.domains.mgmt.user.repo_manager as repo_manager
    import src.domains.mgmt.user.db as user_db
    import src.api.deps as deps
    import src.domains.mgmt.public as mgmt_public

    impl = FakePorts(world)
    repos_port.bind(impl, replace=True)
    tokens_port.bind(impl, replace=True)
    accounts_port.bind(impl, replace=True)

    provider = FakeProvider(world.user_tokens)
    monkeypatch.setattr(tr, "create_provider", lambda name: provider, raising=False)
    monkeypatch.setattr(tr, "create_provider_from_repo_key", lambda rk: provider,
                        raising=False)
    monkeypatch.setattr(repo_manager, "repo_token_getters",
                        lambda provider_name: {}, raising=False)
    monkeypatch.setattr(deps, "get_user_token_for",
                        lambda username, user_id="", provider="gitee":
                        world.user_tokens.get(str(user_id), ""), raising=False)
    monkeypatch.setattr(user_db, "get_host_user_id", lambda rk: world.host_user_id,
                        raising=False)
    monkeypatch.setattr(user_db, "get_host_vcs_username", lambda rk: world.host_username,
                        raising=False)
    monkeypatch.setattr(user_db, "get_repo_credential_meta",
                        impl.get_repo_credential_meta, raising=False)
    monkeypatch.setattr(mgmt_public, "repo_bot_token_status_any",
                        impl.repo_bot_token_status_any, raising=False)
    return provider