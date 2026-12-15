from __future__ import annotations
from typing import Protocol
import logging

log = logging.getLogger("devops-bot")


class WorkerServices(Protocol):

    async def issue_proxy_token(self, task_id: str, backend_name: str) -> str:
        ...

    async def revoke_proxy_token(self, task_id: str) -> None:
        ...


def create_worker_services(client=None, is_local: bool = False) -> WorkerServices:
    if is_local:
        from .local_services import LocalWorkerServices
        return LocalWorkerServices()
    else:
        if client is None:
            raise ValueError("remote worker services requires RuntimeClient")
        from .remote_services import RemoteWorkerServices
        return RemoteWorkerServices(client)
