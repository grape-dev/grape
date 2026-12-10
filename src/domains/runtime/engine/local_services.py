
import asyncio


class LocalWorkerServices:

    async def issue_proxy_token(self, task_id: str, backend_name: str) -> str:
        from src.domains.runtime.agents.sandbox.token import issue_proxy_token
        return await asyncio.to_thread(issue_proxy_token, task_id, backend_name)

    async def revoke_proxy_token(self, task_id: str) -> None:
        from src.domains.runtime.agents.sandbox.token import revoke_proxy_token
        await asyncio.to_thread(revoke_proxy_token, task_id)
