from abc import ABC, abstractmethod
from typing import Any


class InsightService(ABC):

    @abstractmethod
    def log_obs(self, entry: dict) -> Any:
        pass

    @abstractmethod
    def log_llm_usage(self, usage: dict) -> Any:
        pass

    @abstractmethod
    def log_api_latency(self, entry: dict) -> Any:
        pass

    @abstractmethod
    def query_metrics(self, repo_key: str, window: str = "1h") -> list:
        pass

    @abstractmethod
    def query_slo(self, repo_key: str) -> list:
        pass

    @abstractmethod
    def query_alerts(self, repo_key: str) -> list:
        pass

    @abstractmethod
    def aggregate_llm_usage(self, engine_ids: list) -> list:
        pass

    @abstractmethod
    def aggregate_runtime_stats(self) -> dict:
        pass
