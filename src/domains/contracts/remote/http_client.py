from __future__ import annotations

from typing import Any

from src.kernel.gsb.client import GsbClient


class ServiceHttpClient:

    def __init__(self, service_name: str, base_url: str | None = None):
        self.service_name = service_name
        self._client = GsbClient(
            service_name,
            caller_name=__import__("os").environ.get("GRAPE_SERVICE_NAME", "unknown"),
        )
        if base_url:
            resolved = base_url
            if base_url.startswith("${") and base_url.endswith("}"):
                env_key = base_url[2:-1]
                import os
                resolved = os.environ.get(env_key, f"http://localhost:{_DEFAULT_PORT.get(service_name, 38080)}")
            self._client._cached_url = resolved
            self._client._cached_at = float("inf")

    def get(self, path: str, params: dict | None = None) -> Any:
        return self._client.get(path, params=params)

    def post(self, path: str, json_data: dict | None = None, *,
             idempotent: bool | None = None) -> Any:
        return self._client.post(path, json_data=json_data, idempotent=idempotent)

    def stream_sse(self, path: str):
        yield from self._client.stream_sse(path)

    def with_timeout(self, timeout_seconds: float | None):
        return self._client.with_timeout(timeout_seconds)

    def close(self) -> None:
        self._client.close()


_DEFAULT_PORT = {
    "mgmt": 38080,
    "runtime": 38082,
    "insight": 38083,
}
