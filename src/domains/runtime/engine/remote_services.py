

class RemoteWorkerServices:
    def __init__(self, client):
        self._client = client

    async def issue_proxy_token(self, task_id: str, backend_name: str) -> str:
        return await self._client.issue_proxy_token_remote(task_id, backend_name)

    async def revoke_proxy_token(self, task_id: str) -> None:
        await self._client.revoke_proxy_token_remote(task_id)
