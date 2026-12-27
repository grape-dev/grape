from abc import ABC, abstractmethod
from typing import Any


class MgmtService(ABC):

    @abstractmethod
    def authz_check(self, payload: dict) -> dict:
        pass

    @abstractmethod
    def context_ingest_webhook(self, repo_key: str, provider: str, event_header: str,
                               payload: dict, delivery_id: str = "") -> str:
        """Record a verified repository webhook delivery for context production."""

    @abstractmethod
    def get_repo_webhook_config(self, repo_key: str) -> dict:
        pass

    @abstractmethod
    def get_agent_session(self, repo_key: str, agent_type: str) -> dict:
        pass

    @abstractmethod
    def get_scene_config(self, repo_key: str) -> list:
        pass

    @abstractmethod
    def get_scene_pool_engine_ids(self, scene_id: str) -> list:
        pass

    @abstractmethod
    def resolve_registered_scene_id(self, scene_id: str, repo_key: str = "") -> str:
        pass

    @abstractmethod
    def get_repo_scene(self, repo_key: str) -> str:
        pass

    @abstractmethod
    def get_default_fallback_scene(self, repo_key: str) -> str:
        pass

    @abstractmethod
    def trusted_proxies(self) -> list:
        pass

    @abstractmethod
    def resolve_client_ip(self, peer: str, forwarded_for: str = "",
                          proxy_mark: str = "") -> str:
        pass

    @abstractmethod
    def repo_org_id(self, repo_key: str) -> str:
        pass

    @abstractmethod
    def is_org_personal(self, org_id: int) -> bool:
        pass

    @abstractmethod
    def verify_session_token(self, token_hash: str) -> dict:
        pass

    @abstractmethod
    def get_bot_config(self, repo_key: str) -> dict:
        pass

    @abstractmethod
    def get_skill(self, skill_id: str) -> Any:
        pass


    @abstractmethod
    def get_repo_bundle(self, repo_key: str) -> dict:
        pass

    @abstractmethod
    def get_account(self, account_id: str) -> dict:
        pass

    @abstractmethod
    def get_knowledge(self, knowledge_id: int) -> dict:
        pass

    @abstractmethod
    def get_user_mapping_batch(self, keys: list) -> list:
        pass


    @abstractmethod
    def get_repo_platform_cards(self, enabled_only: bool = True) -> list:
        pass


    @abstractmethod
    def get_security_keyring_raw(self) -> dict:
        pass

    @abstractmethod
    def save_security_keyring_raw(self, raw: str) -> str:
        pass

    @abstractmethod
    def ensure_security_keyring_table(self) -> None:
        pass

    @abstractmethod
    def verify_security_keyring_table(self) -> bool:
        pass

