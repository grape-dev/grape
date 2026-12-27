from abc import ABC, abstractmethod
from typing import Any


class RuntimeService(ABC):

    @abstractmethod
    def get_events(self, repo_key: str, limit: int = 50) -> list:
        pass

    @abstractmethod
    def get_event_detail(self, seq: int) -> dict:
        pass

    @abstractmethod
    def get_tasks(self, repo_key: str, limit: int = 50) -> list:
        pass

    @abstractmethod
    def get_task_messages(self, task_id: str, after_id: int = 0) -> list:
        pass

    @abstractmethod
    def get_runtimes(self) -> list:
        pass

    @abstractmethod
    def get_issue_state(self, repo_key: str, issue_number: int) -> dict:
        pass

    @abstractmethod
    def list_credential_rows(self) -> list:
        pass

    @abstractmethod
    def list_engine_tags(self, runtime_id: int, enabled_only: bool = True) -> list:
        pass

    @abstractmethod
    def get_agent_session_row(self, repo_keys: list, agent_type: str, token_field: str) -> list:
        pass

    @abstractmethod
    def get_event_status_counts(self, repo_keys: list, agent_type: str) -> list:
        pass

    @abstractmethod
    def search_events(self, repo_keys: list, agent_type: str, keyword: str = "",
                      page: int = 1, page_size: int = 10) -> dict:
        pass

    @abstractmethod
    def event_seq_page(self, repo_keys: list, agent_type: str, seq: int,
                       keyword: str = "", page_size: int = 10) -> "int | None":
        pass

    @abstractmethod
    def get_credential_health_rows(self) -> list:
        pass

    @abstractmethod
    def get_inflight_task_count(self, repo_keys: list) -> int:
        pass

    @abstractmethod
    def get_issue_card(self, repo_key: str, issue_number: "int | str") -> dict:
        pass

    @abstractmethod
    def update_issue_state(self, repo_key: str, issue_number: int, patch: dict) -> Any:
        pass

    @abstractmethod
    def get_chat_conversations(self, repo_key: str, limit: int = 50) -> list:
        pass

    @abstractmethod
    def get_chat_messages(self, conv_id: str, limit: int = 100, before: int = 0) -> list:
        pass


    @abstractmethod
    def list_skills(self, repo_key: str = "", q: str = "", limit: int = 50,
                    offset: int = 0) -> list:
        pass

    @abstractmethod
    def get_skill_detail(self, skill_id: int) -> dict:
        pass

    @abstractmethod
    def list_engine_capabilities(self, limit: int = 500) -> list:
        pass

    @abstractmethod
    def get_runtime_credential_meta(self, runtime_id: int) -> dict:
        pass

    @abstractmethod
    def get_meta_namespace(self, namespace: str) -> dict:
        pass

    @abstractmethod
    def get_tasks_batch(self, task_ids: list) -> list:
        pass

    @abstractmethod
    def get_task_stats(self, repo_key: str = "", since: str = "") -> dict:
        pass


    @abstractmethod
    def user_business_table_counts(self, user_id: Any) -> dict:
        pass

    @abstractmethod
    def reconcile_engine_references(self, runtime_ids: list, keep_id: int = 0,
                                    reason: str = "") -> dict:
        pass

    @abstractmethod
    def transfer_user_business_data(self, from_user_id: Any, to_user_id: Any) -> dict:
        pass
